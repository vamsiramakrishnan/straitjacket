"""PreToolUse context guard (SPEC §10.2, §11).

Latency contract: this module is on the hot path of every intercepted tool
call, in a fresh interpreter each time, so its import graph is paid thousands
of times a session. It never touches the artifact store, git, or the network.

Nothing here is "already loaded" and therefore free — `ctx.cli`'s fast path
imports only `sys`, so this module pays for its entire graph on every call.
(This contract used to assert the opposite, which is how the graph came to be
the dominant term in per-call latency: it costs an order of magnitude more
than classification itself, which is a few hundred microseconds.) Measured
end-to-end (median wall clock of the real
`ctx hook claude-code pre-tool-use` subprocess, n=51 interleaved, CPython
3.11, warm page cache; bare `python -c pass` on the same box is 10.3 ms, so
that is the floor):

    payload            before     after
    Bash (command)     41.5 ms    23.9 ms
    Read               34.9 ms    27.2 ms
    Grep (search)      29.9 ms    22.2 ms

The budget this module actually holds itself to, and what enforces it:

* Module scope imports **json, os, re, shlex, sys only** — nothing that
  transitively pulls `typing` (~4.3 ms), `pathlib` (~4.7 ms), `dataclasses`
  (~9.8 ms via `inspect` → `ast`/`dis`/`tokenize`/`linecache`), `tempfile`,
  `subprocess`, `argparse`, or any third-party module. Those figures are the
  marginal cost each one adds back to *this* graph, measured the same way.
  `os.path` does the path work; `Path` is for globbing and `.parts`, neither
  of which happens per call.
* Annotations only ever need `Any`, and `from __future__ import annotations`
  makes annotations strings, so `typing` is imported nowhere at runtime.
* `tomllib` (~4 ms) is imported lazily inside `_load_guard_policy` and only
  when a policy TOML is actually present *and* the parsed-policy cache is
  stale — the steady state never pays it.
* The same discipline binds `ctx.engagement`, `ctx.reflex` and
  `ctx.substitute`, because this module imports them per call; a heavy import
  added to any of them lands on this hot path.
* Per-call work is incremental or bounded, never proportional to session
  history: see `_failure_available` (cursor over an append-only ledger, not a
  rescan) and `_symbols_resolvable` (bounded level-order scan, not `os.walk`).

Output contract: exactly one JSON object on stdout for every code path.

Internal errors never silently become permission. On the INPUT side
(PreToolUse) an internal error follows ``[guard] internal_error``: ``allow``
by default (a broken guard must not brick the workspace, SPEC §10.2),
``deny`` when configured — and that ``deny`` is honoured even if the failure
happened while loading the policy itself. When the configured value cannot be
determined at all (a ctx.toml that is present but unreadable), the guard
answers ``force_ask`` rather than guessing in either direction. Every internal
error is recorded as one line in ``.ctx-session-reads/guard-failures.jsonl``
with the stage that broke.

On the OUTPUT side the emission gate (``_emission_gate``) fails CLOSED: once a
tool result is known to be over budget, no bug in gate code may release it raw.
Failures there degrade to a bounded digest carrying a retrieval handle
(``ctx get blob:<id>``, or a spill file under
``.ctx-session-reads/gate-fallback/`` if the store is what broke) — bounded and
retrievable, never "everything" and never "nothing".

Two-layer steering design ("rewrite, don't reject"):

* Layer 1 — classification. ``classify()`` always keeps the canonical
  ``decision`` field stable ("allow" / "deny" / "force_ask") exactly as in
  the deny-with-remediation contract, so ``ctx doctor`` and policy tests can
  assert on it. When ``[guard] steering`` is ``"auto"`` (default) or
  ``"rewrite"``, an eligible deny (or compound-shell force_ask) additionally
  carries a ``rewrite`` field: ``{"updatedInput": {...}, "reason": "..."}``
  describing a transparent input substitution (route the command through
  ``ctx run``, bound an oversized read with ``limit``, cap a single-file
  grep with ``-m``). Under ``steering = "deny"`` no ``rewrite`` is ever
  attached and behavior is byte-identical to the pure deny contract.

* Layer 2 — dialect emission. Each emitter decides what a ``rewrite`` means
  on the wire: the antigravity emitter turns it into the canonical
  substitution form ``{"decision": "allow", "updatedInput": {...},
  "reason": "..."}``; the claude-code emitter turns it into
  ``hookSpecificOutput`` with ``permissionDecision: "allow"`` and
  ``updatedInput`` (https://code.claude.com/docs/en/hooks). Decisions
  without a ``rewrite`` pass through the emitters unchanged.

Never rewritten: ctx-routed commands (already allowed; the wait steering may
only re-aim a ctx wait or a poll loop, see ``_wait_steer``), secret-path and
outside-workspace force_asks, and interactive-suspect commands (pagers,
bare REPLs, stdin consumers, ``head -f``).

Wait steering (cache-aware waiting, docs/WAITING.md): a long-runner the guard
captures backgrounds after the ``[jobs] wait_slice_s`` slice (``ctx run
--bg-after P``), Claude Code's Bash timeout is raised above it (raise-only),
ctx's own waits stay within the slice, and ``sleep N; ctx job <id>`` or a
second plain ``ctx job <id>`` in a row becomes ``ctx job <id> --wait``.

Session read ledger ("death by a thousand small reads"): single native reads
under ``max_inline_bytes`` pass raw, but a session that walks a codebase
file-by-file is cumulatively unbounded. Every allowed native Read is charged
to a per-session byte counter stored at
``<workspace>/.ctx-session-reads/<session_id>.count`` (a single ASCII
integer; rewritten oversized reads are charged ``max_inline_bytes``). Once
the cumulative total exceeds ``[budgets] session_read_budget_bytes``
(default 256 KiB), further reads come under graduated pressure: under
rewrite steering they are allowed but bounded via ``updatedInput`` with a
small ``limit`` window; under ``steering = "deny"`` they are denied with the
ctx remediation. All ledger IO is fail-open — any error degrades to counting
nothing, never blocking a read. Reads of the ledger directory itself are
never counted. Projects should add ``.ctx-session-reads/`` to their
``.gitignore``; the leading dot keeps it out of casual listings.

Window-pressure loop: the Tier-0 observer proxy writes ground truth about
context-window fullness to ``<workspace>/.ctx-session-reads/proxy/window.json``
(``{"window_pct": float, "budget_pct": float, ...}``). ``budget_pct`` is the
prompt's share of the working budget, ``min(window, 200K)`` by default (see
:func:`ctx.proxywindow.budget_pct`). When it reaches
``[budgets] window_pressure_pct`` (default 70), the guard tightens: the
effective ``max_inline_bytes``, ``session_read_budget_bytes``, and head/tail
``-n`` cap are scaled by ``max(0.25, 1 - (budget_pct - threshold)/100*2)``
and affected reason strings gain a suffix like
`` [window 84% full — budgets tightened]``. Reading the window file is
fail-open (missing/corrupt → no pressure); below the threshold behavior is
byte-identical to the unpressured guard.

Learned policy epochs: ``<workspace>/ctx-policy.toml`` (compiled by
``ctx.policy`` from run telemetry, reviewed and committed like code) may
promote command signatures whose observed output is reliably small. Promoted
signatures behave exactly like ``guard.allow_commands`` canonical prefixes;
demoted signatures are never allowed via promotion (checked first). The file
is read fail-open — a corrupt policy changes nothing.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import stat
import sys
import threading


class _ThreadLocalDict:
    """Thread-local dict facade so concurrent resident hook calls never race."""

    def __init__(self) -> None:
        self._local = threading.local()

    def _data(self) -> dict[str, Any]:
        d = getattr(self._local, "data", None)
        if d is None:
            d = {}
            self._local.data = d
        return d

    def __getitem__(self, key: str) -> Any:
        return self._data()[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._data()[key] = value

    def __delitem__(self, key: str) -> None:
        del self._data()[key]

    def __contains__(self, key: object) -> bool:
        return key in self._data()

    def __len__(self) -> int:
        return len(self._data())

    def __iter__(self) -> Any:
        return iter(self._data())

    def __bool__(self) -> bool:
        return bool(self._data())

    def get(self, key: str, default: Any = None) -> Any:
        return self._data().get(key, default)

    def pop(self, key: str, *args: Any) -> Any:
        return self._data().pop(key, *args)

    def clear(self) -> None:
        self._data().clear()

    def update(self, *args: Any, **kwargs: Any) -> None:
        self._data().update(*args, **kwargs)

    def setdefault(self, key: str, default: Any = None) -> Any:
        return self._data().setdefault(key, default)

    def copy(self) -> dict[str, Any]:
        return self._data().copy()

    def items(self) -> Any:
        return self._data().items()

    def keys(self) -> Any:
        return self._data().keys()

    def values(self) -> Any:
        return self._data().values()

    def __repr__(self) -> str:
        return repr(self._data())

# Emission-governor tier size, imported rather than re-typed. ctx.engagement
# is stdlib-only and is already a per-call hot-path module (see
# tests/test_hook_hot_path.py::_HOT_MODULES), so the single source of truth
# costs nothing here. The Rust shim names it again in its own language; the
# two are pinned equal by tests/test_cross_language_constants.py.
from ctx.engagement import EMISSION_NUDGE_TOKENS_DEFAULT
from ctx.command_spans import ALLOW as SPAN_ALLOW
from ctx.command_spans import CAPTURE as SPAN_CAPTURE
from ctx.command_spans import classify_command_span, git_subcommand
from ctx.guard_policy import choose_guard

# The governance table (which route each host's native tools take). Imported,
# not re-typed, so the classifier below cannot drift from what `ctx coverage`
# reports and the registration tests pin. It imports nothing.
from ctx import governance as _gov

# The house ledger directory, named and joined in exactly one place
# (ctx.sessiondir). That module imports `os` only, for this contract.
from ctx import gate_policy
from ctx.proxywindow import budget_pct, finite_number, pressure_factor, read_window_doc
from ctx.sessiondir import LEDGER_DIR_NAME as _LEDGER_DIR_NAME
from ctx.sessiondir import session_reads_dir
from ctx.secretpaths import CREDENTIAL_PATTERN as _CREDENTIAL_PATTERN

# Cache-aware waiting (docs/WAITING.md): the one definition of the wait slice.
# ctx.cachettl imports nothing, so the single source of truth costs nothing.
from ctx.cachettl import MAX_WAIT_SLICE_S as _MAX_WAIT_SLICE_S
from ctx.cachettl import WAIT_SLICE_S as _WAIT_SLICE_S

# Media reads (ctx.mediaread): what the read guard does with an image, video
# or audio file. That module is imported only once a path's suffix says it
# may be media; until then the whole cost is one set lookup on these
# suffixes (pinned equal to mediaread's own table by tests/test_media_read.py).
_MEDIA_SUFFIXES = frozenset({
    "png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff", "ico",
    "mp4", "m4v", "mov", "mkv", "webm", "avi",
    "mp3", "wav", "flac", "ogg", "oga", "opus", "m4a"})
#: [media] values and hosts, restated for the policy dict (pinned to
#: ctx.mediaread and ctx.config by tests/test_media_read.py).
_MEDIA_IMAGE_MODES = ("advise", "redirect", "off")
_MEDIA_VIDEO_MODES = ("steer", "off")
_MEDIA_HOSTS = ("claude-code", "codex")


def _maybe_media(path_str: str) -> bool:
    """Could this path be media? From the name alone; no system call."""
    dot = path_str.rfind(".")
    return (dot >= 0 and len(path_str) - dot <= 6
            and path_str[dot + 1:].lower() in _MEDIA_SUFFIXES)

# `pathlib` (~4.2 ms) and `typing` (~2.3 ms) are deliberately NOT imported at
# module scope — see the latency contract above. Every path expression on the
# per-call path uses `os.path`, which is already loaded; the one `Path` this
# module still needs is in `main_session_start`, which runs once per session
# next to far heavier imports and takes it lazily. `Any` is only ever an
# annotation, and `from __future__ import annotations` makes annotations
# strings, so it is never needed at runtime. The guard below is spelled with a
# local constant rather than `from typing import TYPE_CHECKING`, because that
# import would pull in the very module the hot path is avoiding.
# What each host dialect's hook contract can actually do. This mirrors
# HostSpec.input_substitution / output_substitution in ctx.hosts, and is kept
# as a local literal rather than imported because this module has a latency
# contract (above) that forbids pulling ctx.hosts — and with it the price
# table — onto the per-call path. The two are pinned together by
# tests/test_dialect_conformance.py, which fails if they ever disagree: the
# duplicated-knowledge bug this project already shipped once (an assumed
# Antigravity contract that hosts.py and hook.py each described differently)
# is exactly what that test exists to catch.
#
#   input_substitution  — PreToolUse can rewrite the tool's arguments (on a
#                         host in ctx.governance.REWRITABLE, only for the
#                         tools named there)
#   output_substitution — PostToolUse can replace the tool's result
DIALECT_CAPS: dict[str, dict[str, bool]] = {
    "claude-code": {"input_substitution": True, "output_substitution": True},
    "codex": {"input_substitution": True, "output_substitution": True},
    # agy 1.5.5, observed live: a PreToolUse `overwrite` is merged into the
    # tool's args before it runs (run_command, read_file); PostToolUse still
    # accepts only {} and its payload carries no result.
    "antigravity": {"input_substitution": True, "output_substitution": False},
    "hermes": {"input_substitution": True, "output_substitution": True},
    "omp": {"input_substitution": True, "output_substitution": True},
    "opencode": {"input_substitution": True, "output_substitution": True},
    "dsh": {"input_substitution": False, "output_substitution": True},
}


#: Dialects whose PreToolUse rewrite reaches the host as new arguments and
#: nothing else: ``ctx.native_hooks.decision_for`` sends them ``{"action":
#: "rewrite", "input": ...}``, and their plugins (``data/native-hooks/``
#: ``opencode.mjs``, ``hermes.py``, ``omp.mjs``) apply only the input. A
#: reason or context given with a rewrite never reaches the model there, so
#: a rewrite that is honest only with its note (the grep cap, which cuts what
#: grep prints) is not made on them. tests/test_native_hooks.py pins this set
#: to what ``decision_for`` drops.
_REWRITE_CARRIES_NO_NOTE = frozenset({"hermes", "omp", "opencode"})


def _rewrite_note_reaches_model(policy: dict[str, Any]) -> bool:
    """Will the note sent with a rewrite reach the model on this host?

    Not on the dialects in :data:`_REWRITE_CARRIES_NO_NOTE`. Not on
    Antigravity 1.5.4 and later either: there a rewrite goes out as an
    ``allow`` with an ``overwrite``, and the live agy 1.5.5 record
    (evals/agy-rewrite-live-2026-11-11.md) shows the model the host's fixed
    notice ("A pre-tool hook changed the arguments of this tool call before
    it ran.") and the output, and no recorded run shows it an allow's
    reason. An older Antigravity payload (:func:`_agy_legacy`) gets the
    rewrite as a deny, whose reason the model reads. A call classified with
    no host named keeps the note.
    """
    flavor = policy.get("_flavor")
    if flavor in _REWRITE_CARRIES_NO_NOTE:
        return False
    if flavor == "antigravity":
        trusted = policy.get("_trusted")
        payload = trusted.get("_payload") if isinstance(trusted, dict) else None
        return _agy_legacy(payload if isinstance(payload, dict) else None)
    return True


def can_substitute_output(flavor: str) -> bool:
    """True when this dialect's PostToolUse can replace a tool result."""
    return DIALECT_CAPS.get(flavor, {}).get("output_substitution", False)


def can_substitute_input(flavor: str) -> bool:
    """True when this dialect's PreToolUse can rewrite tool arguments
    (for at least some tools; see :func:`can_rewrite_call`)."""
    return DIALECT_CAPS.get(flavor, {}).get("input_substitution", False)


def _agy_legacy(payload: dict[str, Any] | None) -> bool:
    """An Antigravity payload from before agy 1.5.4, which added
    ``hookEventName`` (agy changelog, 1.5.4). Rewriting was observed on 1.5.5
    only, so such a host keeps the deny-and-steer contract."""
    return not isinstance((payload or {}).get("hookEventName"), str)


def can_rewrite_call(flavor: str, name: str | None, payload: dict[str, Any] | None = None) -> bool:
    """Will this host apply a rewrite of this particular call's arguments?"""
    if not _gov.can_rewrite(flavor, name, DIALECT_CAPS.get(flavor, {})):
        return False
    return not (flavor == "antigravity" and _agy_legacy(payload))


TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

DECISION_ALLOW = {"decision": "allow"}

# ---------------------------------------------------------------- classifier
# Commands whose output is unbounded or unknown: deny with a ctx remediation.
_UNBOUNDED_CMDS = {
    "pytest", "py.test", "jest", "vitest", "mocha", "tox", "nox",
    "make", "cmake", "ninja", "bazel", "mvn", "gradle", "gradlew",
    "cargo", "go", "tsc", "eslint", "ruff", "mypy", "pyright", "flake8", "pylint",
    "find", "rg", "grep", "egrep", "fgrep", "ag", "ack",
    "cat", "tac", "less", "more", "strings", "xxd", "hexdump", "od",
    "journalctl", "dmesg", "docker", "podman", "kubectl", "helm",
    "terraform", "pulumi", "aws", "gcloud", "az",
    "curl", "wget", "http", "httpie",
    "npm", "npx", "yarn", "pnpm", "bun", "pip", "uv", "poetry", "pipenv",
    "tree", "du", "ps", "lsof", "netstat", "ss", "strace", "ltrace",
}

# git subcommands that flood; the rest of git is judged separately.
_GIT_UNBOUNDED = {"log", "diff", "show", "blame", "reflog", "shortlog", "whatchanged"}
# git listings: one line per file, object, commit or ref, so a repository's
# size is their output's size. Captured when run on their own, unless the
# arguments bound them (_git_listing_bounded); as a part of a compound they
# are judged as before (allowed), so pipelines keep their verdicts.
_GIT_LISTINGS = frozenset({"ls-files", "ls-tree", "rev-list", "grep", "for-each-ref",
                           "ls-remote", "show-ref"})

# Read-only text tools: output that grows with their input (or, for seq, with
# their arguments). On their own they are captured like cat; the forms that
# write a file (_text_reader_writes) are judged as an unknown command is. As
# compound parts they keep their old verdicts. `yes`, `tee` and `tr` are not
# here: one never ends, one writes files, one is judged as a filter only.
_TEXT_READERS = frozenset({"nl", "fold", "fmt", "column", "paste", "comm", "seq", "sort",
                           "cut", "uniq", "base64", "rev", "expand", "unexpand"})

# Text-transform tools (M-K5.3, docs/SUBSTRATE.md): read-only invocations
# are unbounded-output commands (→ ctx run capture, like grep/find); an
# IN-PLACE invocation is a structural-rewrite smell and force_asks with a
# preview-first remediation — a textual approximation of a codemod is the
# bug-generator failure mode, so it is never silently rerouted.
_TEXT_TOOLS = {"sed", "awk", "gawk", "mawk", "nawk"}
_SED_INPLACE_RE = re.compile(r"^-[a-zA-Z]*i")  # -i, -i.bak, clustered -ni

# Bounded-by-construction commands: allow natively.
_BOUNDED_CMDS = {
    "pwd", "whoami", "hostname", "true", "false", "echo", "printf",
    "which", "type", "basename", "dirname", "realpath", "date", "uname",
    "mkdir", "touch", "cd", "test", "sleep", "wc", "md5sum", "sha256sum",
}

# Shell metacharacters that make static reasoning unreliable. A line break
# separates commands exactly like `;` (`ls\ncat big.log` runs both), so it is
# one too; without it every first-program allow below was a bypass.
_SHELL_META_RE = re.compile(r"[|;&<>`$(){}\\\n\r]|\|\||&&|\$\(")

class _LazyRe:
    """A regex compiled on first use: the read rule's patterns cost nothing
    on a call that never judges a path (the hook is a fresh process per
    call, so module-level compiles are paid every time)."""

    __slots__ = ("_args", "_rx")

    def __init__(self, *args):
        self._args, self._rx = args, None

    def __getattr__(self, name):
        if self._rx is None:
            self._rx = re.compile(*self._args)
        return getattr(self._rx, name)


# The token used to have to be a WHOLE path component, so `secrets.json`,
# `my-secrets.yaml` and `app-credentials.env` all walked past the guard --
# a classifier whose entire job is to catch secret-bearing paths, blind to
# the most ordinary way of naming one. Tokens may now appear inside a
# filename, bounded by non-letters so `secretary.py` is still not a secret.
# For a safety classifier the failure direction must be over-matching: a
# false positive costs one permission prompt, a false negative leaks a key.
#
# Well-known credential files by name (.netrc, .npmrc, *.tfvars ...): one list,
# ctx.secretpaths, shared with retrieval, in any letter case, with backup
# suffixes and without template copies.
_SECRET_PATH_RE = _LazyRe(
    r"(^|/)(\.env(\..*)?|\.aws|\.ssh|\.config/gcloud)(/|$)"
    r"|(?<![A-Za-z])(secrets?|credentials?)(?![A-Za-z])"
    r"|\.(pem|key)$|id_rsa|id_ed25519|" + _CREDENTIAL_PATTERN,
)

# Secret filenames carrying neither a slash nor a dot: without this the
# path-shape filter below would skip them.
_SECRET_BARE_RE = re.compile(r"^(id_rsa|id_ed25519|id_ecdsa|id_dsa|(?i:_netrc)~?)$")

def _is_secret_path(path_str: str, root: str | None = None) -> bool:
    """Does this path name -- or the file it actually opens -- bear secrets?

    A name-based denylist has to look at the name the FILESYSTEM will open.
    Both doors onto this guard matched the literal argument only, so
    ``ln -s .env notes.txt`` was a complete bypass: an innocuous name for the
    same bytes, which is the cheapest possible attack on a rule expressed as
    a regex over strings. docs/TROUBLESHOOTING.md promises the guarantee is
    blanket, so the resolution belongs inside the guard rather than at one
    caller.

    Both the literal name and the resolution are judged WORKSPACE-RELATIVE
    when they land inside the workspace, and in full when they land outside.
    Absolute paths were previously judged whole, so a checkout at
    ``~/my-credentials/`` or ``~/.aws-tools/`` force-asked every native Read
    in it -- the guard failing loudly instead of working. The distinction is
    the useful one either way: a secret token in the path BELOW the root is
    about this file, and one above the root is about where you keep your
    code.

    Resolution is best-effort: a path that does not exist yet, or that
    cannot be resolved, is judged on its name alone.
    """
    literal = str(path_str)
    if _SECRET_PATH_RE.search(_scoped_path(literal, root)):
        return True
    try:
        raw = os.path.expanduser(literal)
        base = root or os.getcwd()
        real = os.path.realpath(raw if os.path.isabs(raw) else os.path.join(base, raw))
    except (OSError, ValueError):
        return False
    return bool(_SECRET_PATH_RE.search(_scoped_path(real, root)))


def _scoped_path(path_str: str, root: str | None) -> str:
    """The part of a path the guard should judge, in POSIX form.

    Inside the workspace: the workspace-relative part. Outside (or with no
    workspace): the whole thing.
    """
    p = str(path_str).replace("\\", "/")
    if not root:
        return p
    try:
        root_abs = os.path.realpath(root)
        cand = os.path.abspath(os.path.expanduser(str(path_str)))
        if cand == root_abs or cand.startswith(root_abs + os.sep):
            return os.path.relpath(cand, root_abs).replace("\\", "/")
    except (OSError, ValueError):
        pass
    return p


_HEAD_TAIL_MAX = 400  # max -n allowed for native head/tail
# A bound expressed in LINES cannot see a request expressed in BYTES:
# `head -c 200000 f` walked straight past the -n guard. Aligned with
# max_inline_bytes so both spellings of "a small slice" agree.
_HEAD_TAIL_MAX_BYTES = 16384

_MAX_INLINE_BYTES_DEFAULT = 16384
_MAX_INLINE_LINES_DEFAULT = 240
_SESSION_READ_BUDGET_DEFAULT = 262144  # 256 KiB of raw native reads per session
# Floor for the escalating over-budget read window: below this a bounded read
# stops being evidence and becomes a round trip that teaches the model nothing.
_OVER_BUDGET_MIN_LINES = 20
_WINDOW_PRESSURE_PCT_DEFAULT = 70  # window fullness (%) at which budgets tighten
# Universal emission gate: a PostToolUse tool result larger than this many
# bytes is replaced by a bounded digest. Keep in sync with config.Budgets.
_MAX_TOOL_OUTPUT_BYTES_DEFAULT = 16384
_POLICY_FILENAME = "ctx-policy.toml"  # compiled learned-policy epoch
# Internal-error telemetry + the emission gate's fail-closed spill area.
_GUARD_FAILURE_LEDGER = "guard-failures.jsonl"
_GATE_FALLBACK_DIR = "gate-fallback"
_GATE_FAILURE_HEAD_BYTES = 2048  # bounded excerpt inside a gate-failure digest
_GREP_MATCH_CAP = 25  # -m injected into single-file grep under rewrite steering

_REWRITE_REASON = "CTX_CONTEXT_GUARD: routed through ctx for bounded capture"
# A transparent rewrite must be native-shaped where capture buys nothing.
# Measured on DeepSWE (evals/agentbench, haiku): the agent's own commands
# produced a median of 91-277 bytes, yet every routed one came back as a
# receipt (header, command echo, status line) and a failing `python -c`
# reported ctx's exit 3 instead of the command's 1 — results grew 2-8x and
# the model re-ran identical failing checks. `--passthrough` makes `ctx run`
# print small, complete output verbatim (handle on one trailing line) and
# exit with the wrapped command's own status; large output still digests.
_REWRITE_FLAGS = " --passthrough"

# --- Tool-kind classification -------------------------------------------------
# Which guard branch a tool name takes (edit / command / read / search), matched
# by EXACT name or by whole WORD — never by raw substring. Substring matching
# silently mis-routed unrelated third-party tools: `credit_check` contains
# "edit", `playlist` contains "list", `thread_reply` contains "read". Priority
# order is load-bearing (edit → command → read → search): an `edit_command`-style
# name classifies as edit, exactly as the old ordered `if` chain did.
_TOOL_EXACT_KIND = {
    "patch": "edit", "apply_patch": "edit",
    "create_file": "edit", "replace_file_content": "edit",
    "bash": "command", "shell": "command", "exec": "command",
    "open_file": "read", "view_file": "read",
    "grep": "search", "glob": "search", "find_by_name": "search",
    # Antigravity's semantic search: an exact name, not a word-match, so it is
    # contained under the collapse posture like grep_search/glob_search — while
    # unrelated "*_search" MCP tools (search_issues, search_code, web_search)
    # keep falling through to allow (never denied).
    "codebase_search": "search",
}
# (kind, word-stems): a name matches this kind if any of its words starts with a
# stem. `editor` starts with "edit"; `credit` does not.
_TOOL_STEM_KINDS = (
    ("edit", ("edit", "write")),   # Edit, MultiEdit, str_replace_editor, Write, WriteFile
    ("command", ("command",)),     # run_command, Command
    ("read", ("read",)),           # Read, ReadFile, ReadManyFiles (not thread)
)
# Search family. `list` matches as an exact word (`list_dir` yes, `playlist`
# no). grep/glob match as a whole-word SUFFIX so variants like `ripgrep` /
# `ripgrep_search` route to search — as the old `"grep" in name` substring did
# — while non-search words that merely contain the letters (`telegraph`,
# `playlist`) stay out.
_TOOL_SEARCH_WORDS = frozenset({"list"})
_TOOL_SEARCH_SUFFIXES = ("grep", "glob")


def _tool_words(tool_name: str) -> list[str]:
    """Split a tool name into lowercased words on camelCase and delimiters."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", tool_name)
    return [w.lower() for w in re.findall(r"[A-Za-z0-9]+", spaced)]


def _word_kind(tool_name: str) -> str | None:
    """The legacy name rules: exact shared names, then whole-word stems."""
    exact = _TOOL_EXACT_KIND.get(tool_name.lower())
    if exact:
        return exact
    words = _tool_words(tool_name)
    for kind, stems in _TOOL_STEM_KINDS:
        if any(w.startswith(stems) for w in words):
            return kind
    if any(w in _TOOL_SEARCH_WORDS or w.endswith(_TOOL_SEARCH_SUFFIXES) for w in words):
        return "search"
    return None


def _governed_kind(
    tool_name: str, flavor: str | None = None, payload: dict[str, Any] | None = None
) -> str:
    """The governance-table kind of one tool call. Pure; never None.

    Order is load-bearing:

    1. a tool served by an MCP server is ``mcp`` — never a native file or
       search tool, whatever words its name contains (``mcp__github__list_issues``
       is not a directory listing, ``mcp__fs__read_file`` is not a Read);
    2. the host's exact native table (``ctx.governance.NATIVE``);
    3. on hosts whose names are fully enumerated, or whose MCP names carry no
       namespace, anything unlisted is a generic ``tool`` (output gate);
    4. elsewhere the word rules, else ``tool``.
    """
    if _gov.is_mcp(tool_name, payload):
        return "mcp"
    if flavor:
        listed = _gov.table_kind(flavor, tool_name)
        if listed:
            return listed
    if flavor in _gov.EXACT_ONLY_HOSTS:
        return "tool"
    word = _word_kind(tool_name)
    if flavor and word == "edit":
        # Observe-only is a privilege of tools the table names as edits: an
        # unlisted `write_stdin` or `TodoWrite`, or an editor tool whose view
        # action returns a whole file, would otherwise pass ungated.
        return "tool"
    return word or "tool"


def _tool_kind(
    tool_name: str, flavor: str | None = None, payload: dict[str, Any] | None = None
) -> str | None:
    """Classify a tool name into edit/command/read/search, or None. Pure.

    The guard-branch projection of :func:`_governed_kind`: every kind without
    an input-side branch reads as None, exactly as before."""
    kind = _governed_kind(tool_name, flavor, payload)
    return kind if kind in _gov.GUARD_KINDS else None

# Interactive/stdin-suspect programs: rewriting these into a non-interactive
# `ctx run` capture would hang or change semantics, so they stay plain deny.
_NO_REWRITE_PROGS = {"less", "more", "vi", "vim", "nano", "emacs", "top", "htop", "watch", "ssh", "xargs"}

# A follow flag means the command never exits. `head`/`tail` already refuse to
# be rewritten for this reason, but the same shape rides on journalctl, docker
# logs, kubectl logs and friends — and those were being rewritten into a
# *blocking* `ctx run`, which waits out the full 600s timeout. Steering the
# model into a hang is worse than not steering it at all. These get `--bg`,
# which returns a job handle immediately and is what the skill already teaches.
#
# `-f` is badly overloaded — it is *file* in `grep -f`, `make -f`,
# `docker build -f`, and *force* in `rm -f`/`cp -f`. Treating every `-f` as
# follow backgrounds builds and searches, which is its own bug. So the short
# form counts only for the programs where it genuinely means follow (matched
# with the log-reading subcommand where one exists); the long `--follow` is
# unambiguous and counts anywhere.
_FOLLOW_PROGS = {"tail", "head", "journalctl"}
_FOLLOW_SUBCOMMANDS = {"docker": "logs", "podman": "logs", "kubectl": "logs",
                       "oc": "logs", "nerdctl": "logs", "heroku": "logs"}


def _follows_forever(argv: list[str]) -> bool:
    """Does this invocation follow a stream, so that it never terminates?

    A foreground capture of such a command blocks until the timeout, so the
    caller steers it to `--bg` instead. Conservative by construction: a false
    negative just means the old behaviour, while a false positive would
    background a build the model needed to read inline."""
    if not argv:
        return False
    prog = os.path.basename(argv[0])
    rest = argv[1:]
    if prog == "gh" and (
        rest[:2] == ["run", "watch"] or "--watch" in rest
    ):
        return True
    if any(a == "--follow" or a.startswith("--follow=") for a in rest):
        return True
    short_means_follow = prog in _FOLLOW_PROGS or (
        prog in _FOLLOW_SUBCOMMANDS
        and any(a == _FOLLOW_SUBCOMMANDS[prog] for a in rest)
    )
    if not short_means_follow:
        return False
    return any(
        a == "-f" or (len(a) > 1 and a[0] == "-" and a[1] != "-" and "f" in a[1:])
        for a in rest
    )


_POLICY_CACHE_NAME = "guard-policy-cache.json"


def _policy_cache_key(paths: list[str]) -> list[list[Any]]:
    """Content-addressed rows for every policy source file.

    A missing file contributes a zero row so appearing/disappearing
    invalidates too.  Timestamps are retained as a cheap diagnostic, but the
    digest is authoritative: some filesystems can preserve all stat fields
    across a same-size edit made within one clock tick.
    """
    import hashlib

    key: list[list[Any]] = []
    for p in paths:
        try:
            st = os.stat(p)
            with open(p, "rb") as fh:
                content_id = hashlib.sha256(fh.read()).hexdigest()
            key.append([p, st.st_mtime_ns, st.st_ctime_ns, st.st_size, content_id])
        except OSError:
            key.append([p, 0, 0, 0, ""])
    return key


_MEM_POLICY_LOCK = threading.Lock()
_MEM_POLICY_CACHE: dict[
    tuple[str, str], tuple[bytes | None, bytes | None, dict[str, Any]]
] = {}
_MEM_POLICY_MAX = 64
_MEM_POLICY_READ_CAP = 1048576


def _read_policy_bytes(p: str) -> bytes | None:
    try:
        with open(p, "rb") as fh:
            return fh.read(_MEM_POLICY_READ_CAP)
    except OSError:
        return None


def _copy_policy_dict(src: dict[str, Any]) -> dict[str, Any]:
    return {k: list(v) if isinstance(v, list) else v for k, v in src.items()}


def _env_flag(name: str) -> bool:
    """True when environment variable ``name`` is set to a truthy toggle."""
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def _load_guard_policy(workspace_root: str | None) -> dict[str, Any]:
    """Minimal ctx.toml read for the guard section, plus the compiled
    ctx-policy.toml learned-policy epoch. Never raises.

    The parsed result is cached as JSON in the session ledger keyed by the
    content digest of both source files: TOML parsing (and the tomllib import
    itself, ~5ms) runs only when a source file actually changed.  Reading and
    hashing the small policy sources is the correctness cost on cache hits.
    The cache is a pure derivation of the TOMLs — deleting it is always safe.
    """
    env_unknown = os.environ.get("CTX_GUARD_UNKNOWN_COMMAND", "").strip().lower()
    default_unknown = (
        env_unknown
        if env_unknown in ("allow", "deny", "ask", "force_ask")
        else "force_ask"
    )
    policy: dict[str, Any] = {
        "mode": "guarded",
        "unknown_command": default_unknown,
        "internal_error": "allow",
        "steering": "auto",
        "collapse": True,  # replacement surface (default posture): substitute loop-shapes with collapsed ctx ops; set guard.collapse=false to break-glass off
        # Graduated null plan: a single explicitly named pytest node may run
        # without the ctx capture wrapper on dialects whose PostToolUse hook
        # can replace an unexpected flood. Antigravity can never take it.
        "speculative_native": True,
        "post_edit_diagnostics": True,
        "read_diff_dedup": True,
        "exploration_lsp": True,
        "max_inline_bytes": _MAX_INLINE_BYTES_DEFAULT,
        "max_inline_lines": _MAX_INLINE_LINES_DEFAULT,
        "session_read_budget_bytes": _SESSION_READ_BUDGET_DEFAULT,
        "window_pressure_pct": _WINDOW_PRESSURE_PCT_DEFAULT,
        "max_tool_output_bytes": _MAX_TOOL_OUTPUT_BYTES_DEFAULT,
        "verdict_coverage_gate": False,
        "_explicit_max_inline_bytes": False,
        "_explicit_max_tool_output_bytes": False,
        "_raw_max_inline_bytes": _MAX_INLINE_BYTES_DEFAULT,
        "_raw_max_tool_output_bytes": _MAX_TOOL_OUTPUT_BYTES_DEFAULT,
        "allow_commands": [],
        "deny_commands": [],
        "promoted_commands": [],
        "demoted_commands": [],
        "engagement_mode": "auto",
        "engagement_activate_after": 8,
        "emission_nudge_tokens": EMISSION_NUDGE_TOKENS_DEFAULT,
        # [media] (ctx.mediaread): image reads advise by default, redirect to
        # an overview only on opt-in; video and audio reads are steered.
        "media_image_read": "advise",
        "media_video_read": "steer",
        "media_redirect_budget_ms": 6000,
        # [jobs] wait_slice_s (ctx.config.JobsPolicy): the bound on one
        # `ctx job <id> --wait`, which the wait steering below aims at. The
        # environment (CTX_JOB_WAIT_SLICE_S) is read per call, never cached.
        "job_wait_slice_s": _WAIT_SLICE_S,
        # Provenance of the guard section, NOT a setting: "default" (no
        # ctx.toml), "ok" (parsed), "failed" (present but unreadable /
        # unparseable). The internal-error policy needs to tell "the config
        # says allow" apart from "we could not find out what it says" — with
        # only the values above, a broken ctx.toml is indistinguishable from
        # an absent one, and the deny knob inverts silently.
        "_guard_config": "default",
    }
    if not workspace_root:
        return policy
    path = os.path.join(workspace_root, "ctx.toml")
    ppath = os.path.join(workspace_root, _POLICY_FILENAME)
    raw_cfg = _read_policy_bytes(path)
    raw_pol = _read_policy_bytes(ppath)
    path_is_file = raw_cfg is not None or os.path.isfile(path)
    ppath_is_file = raw_pol is not None or os.path.isfile(ppath)
    if not path_is_file and not ppath_is_file:
        return policy
    mem_cacheable = (
        (raw_cfg is not None or not path_is_file)
        and (raw_pol is not None or not ppath_is_file)
        and (raw_cfg is None or len(raw_cfg) < _MEM_POLICY_READ_CAP)
        and (raw_pol is None or len(raw_pol) < _MEM_POLICY_READ_CAP)
    )
    mem_key = (workspace_root, default_unknown)
    if mem_cacheable:
        with _MEM_POLICY_LOCK:
            cached = _MEM_POLICY_CACHE.get(mem_key)
        if cached is not None and cached[0] == raw_cfg and cached[1] == raw_pol:
            policy.update(_copy_policy_dict(cached[2]))
            return policy
    cache_path = session_reads_dir(workspace_root, _POLICY_CACHE_NAME)
    key = _policy_cache_key([path, ppath]) + [
        ["env:unknown_command", default_unknown],
        # v4: [jobs] wait_slice_s joined the parsed keys; a v3 cache lacks it.
        ["schema", "v4"],
    ]
    try:
        with open(cache_path, encoding="utf-8") as fh:
            doc = json.load(fh)
        if doc.get("key") == key and isinstance(doc.get("policy"), dict):
            # Fresh defaults first so keys added in a newer ctx win over a
            # cache written by an older one.
            policy.update(doc["policy"])
            if mem_cacheable:
                snap = _copy_policy_dict(policy)
                with _MEM_POLICY_LOCK:
                    if len(_MEM_POLICY_CACHE) >= _MEM_POLICY_MAX:
                        _MEM_POLICY_CACHE.clear()
                    _MEM_POLICY_CACHE[mem_key] = (raw_cfg, raw_pol, snap)
            return policy
    except Exception:
        pass
    if path_is_file:
        try:
            import tomllib

            with open(path, encoding="utf-8") as fh:
                raw = tomllib.loads(fh.read())
            # [media] first, on its own: it reads only its own section and
            # cannot raise, so a malformed key elsewhere in the file (which
            # sends the rest of this block to the fail-open default below)
            # never overrides a user's media choice, e.g. image_read = "off".
            media = raw.get("media")
            if isinstance(media, dict):
                # An unknown value keeps the default rather than switching the
                # behavior off or on by accident (same rule as ctx.config).
                image_read = media.get("image_read")
                if image_read in _MEDIA_IMAGE_MODES:
                    policy["media_image_read"] = image_read
                video_read = media.get("video_read")
                if video_read in _MEDIA_VIDEO_MODES:
                    policy["media_video_read"] = video_read
                budget_ms = media.get("redirect_budget_ms")
                if isinstance(budget_ms, int) and not isinstance(budget_ms, bool):
                    policy["media_redirect_budget_ms"] = max(500, min(budget_ms, 8000))
            # [jobs] on its own too, for the same reason: it reads only its own
            # section and cannot raise. A value that is not a number keeps the
            # default (ctx.config._jobs_policy does the same).
            jobs = raw.get("jobs")
            if isinstance(jobs, dict) and "wait_slice_s" in jobs:
                got = _clamp_wait_slice(jobs.get("wait_slice_s"))
                if got is not None:
                    policy["job_wait_slice_s"] = got
            red = raw.get("redaction")
            if isinstance(red, dict):
                # Only what the guard's own messages need: whether redaction
                # is on, and which patterns (clip_redacting honours both).
                policy["redaction_enabled"] = bool(red.get("enabled", True))
                pats = red.get("patterns")
                if isinstance(pats, list):
                    policy["redaction_patterns"] = [str(x) for x in pats]
            guard = raw.get("guard") or {}
            budgets = raw.get("budgets") or {}
            policy["mode"] = str(guard.get("mode", policy["mode"]))
            policy["unknown_command"] = str(guard.get("unknown_command", policy["unknown_command"]))
            policy["internal_error"] = str(guard.get("internal_error", policy["internal_error"]))
            policy["steering"] = str(guard.get("steering", policy["steering"]))
            policy["collapse"] = bool(guard.get("collapse", policy["collapse"]))
            speculative = guard.get(
                "speculative_native", policy["speculative_native"]
            )
            if isinstance(speculative, bool):
                policy["speculative_native"] = speculative
            post_edit_diag = guard.get(
                "post_edit_diagnostics", policy["post_edit_diagnostics"]
            )
            if isinstance(post_edit_diag, bool):
                policy["post_edit_diagnostics"] = post_edit_diag
            read_diff = guard.get(
                "read_diff_dedup", policy["read_diff_dedup"]
            )
            if isinstance(read_diff, bool):
                policy["read_diff_dedup"] = read_diff
            explore_lsp_cfg = guard.get(
                "exploration_lsp", policy["exploration_lsp"]
            )
            if isinstance(explore_lsp_cfg, bool):
                policy["exploration_lsp"] = explore_lsp_cfg
            policy["max_inline_bytes"] = int(
                budgets.get("max_inline_bytes", policy["max_inline_bytes"])
            )
            policy["max_inline_lines"] = int(
                budgets.get("max_inline_lines", policy["max_inline_lines"])
            )
            policy["session_read_budget_bytes"] = int(
                budgets.get("session_read_budget_bytes", policy["session_read_budget_bytes"])
            )
            policy["window_pressure_pct"] = int(
                budgets.get("window_pressure_pct", policy["window_pressure_pct"])
            )
            policy["max_tool_output_bytes"] = int(
                budgets.get("max_tool_output_bytes", policy["max_tool_output_bytes"])
            )
            vcg = budgets.get("verdict_coverage_gate", policy["verdict_coverage_gate"])
            if isinstance(vcg, bool):
                policy["verdict_coverage_gate"] = vcg
            policy["_explicit_max_inline_bytes"] = "max_inline_bytes" in budgets
            policy["_explicit_max_tool_output_bytes"] = "max_tool_output_bytes" in budgets
            policy["_raw_max_inline_bytes"] = policy["max_inline_bytes"]
            policy["_raw_max_tool_output_bytes"] = policy["max_tool_output_bytes"]
            # Repo-tunable classification: prefix matches against canonical argv.
            policy["allow_commands"] = [str(x) for x in guard.get("allow_commands", [])]
            policy["deny_commands"] = [str(x) for x in guard.get("deny_commands", [])]
            eng = raw.get("engagement") or {}
            policy["engagement_mode"] = str(eng.get("mode", policy["engagement_mode"]))
            policy["engagement_activate_after"] = int(
                eng.get("activate_after_calls", policy["engagement_activate_after"])
            )
            policy["emission_nudge_tokens"] = int(
                eng.get("emission_nudge_tokens", policy["emission_nudge_tokens"])
            )
            policy["_guard_config"] = "ok"
        except Exception:
            # Still fail-open for every ordinary budget/mode key (a typo in
            # ctx.toml must not brick the workspace), but record that the
            # values below are OUR defaults and not the user's choices.
            policy["_guard_config"] = "failed"
    # Learned policy epoch (compiled, committed ctx-policy.toml): promoted
    # signatures act like allow_commands prefixes; demoted never do. Read in
    # its own fail-open block so a corrupt epoch cannot poison ctx.toml
    # settings (and vice versa).
    if ppath_is_file:
        try:
            import tomllib

            with open(ppath, encoding="utf-8") as fh:
                praw = tomllib.loads(fh.read())
            if str(praw.get("schema", "")) == "ctx.policy/v1":
                promoted: list[str] = []
                for item in praw.get("promoted") or []:
                    sig = item.get("signature") if isinstance(item, dict) else item
                    if isinstance(sig, str) and sig.strip():
                        promoted.append(sig.strip())
                demoted: list[str] = []
                for item in praw.get("demoted") or []:
                    sig = item.get("signature") if isinstance(item, dict) else item
                    if isinstance(sig, str) and sig.strip():
                        demoted.append(sig.strip())
                policy["promoted_commands"] = promoted
                policy["demoted_commands"] = demoted
        except Exception:
            pass
    try:
        cache_dir = os.path.dirname(cache_path)
        os.makedirs(cache_dir, mode=0o700, exist_ok=True)
        tmp = os.path.join(
            cache_dir, f"{_POLICY_CACHE_NAME}.{os.getpid()}.{os.urandom(4).hex()}"
        )
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"key": key, "policy": policy}))
        os.replace(tmp, cache_path)
    except Exception:
        pass
    if mem_cacheable:
        snap = _copy_policy_dict(policy)
        with _MEM_POLICY_LOCK:
            if len(_MEM_POLICY_CACHE) >= _MEM_POLICY_MAX:
                _MEM_POLICY_CACHE.clear()
            _MEM_POLICY_CACHE[mem_key] = (raw_cfg, raw_pol, snap)
    return policy


def _window_pct(workspace_root: str | None) -> float | None:
    """Ground-truth context-window fullness written by the Tier-0 proxy at
    ``<workspace>/.ctx-session-reads/proxy/window.json``. Fail-open by
    contract: any missing file, IO error, malformed document, or number too
    large for a float → None (no pressure is ever applied because of broken
    telemetry)."""
    return finite_number(read_window_doc(workspace_root).get("window_pct"))


def _pressure_pcts(workspace_root: str | None) -> tuple[float | None, float | None]:
    """``(budget_pct, window_pct)`` from one read of the proxy's window file.
    Budgets tighten on the first (how full the working budget is, see
    :func:`ctx.proxywindow.budget_pct`); the checkpoint hint uses the second.
    Fail-open: either is None when the telemetry does not carry it."""
    doc = read_window_doc(workspace_root)
    pressure = budget_pct(doc)
    # finite_number, not float(): a 400-digit int would raise OverflowError
    # here, and classify() runs this unguarded.
    window = finite_number(doc.get("window_pct"))
    if pressure is not None and not math.isfinite(pressure):
        pressure = None
    return pressure, window


def _apply_window_pressure(
    policy: dict[str, Any], workspace_root: str | None
) -> dict[str, Any]:
    """Close the window-pressure loop. When the proxy-reported working-budget
    fullness (``budget_pct``) reaches ``window_pressure_pct``, return a
    tightened copy of the policy; otherwise return ``policy`` unchanged
    (byte-identical decisions).

    Tightening is the deterministic linear ramp
    (:func:`ctx.proxywindow.pressure_factor`)

        factor = max(0.25, 1 - (budget_pct - threshold) / 100 * 2)

    i.e. budgets shrink 2 percentage points per point of fullness
    above the threshold, floored at a quarter of their configured values
    (threshold 70: 84% full → factor 0.72; ≥ 107.5% would floor at 0.25).
    The factor scales ``max_inline_bytes``, ``session_read_budget_bytes``,
    and the head/tail ``-n`` cap; affected reasons carry ``_window_note``."""
    pct, window_pct = _pressure_pcts(workspace_root)
    if pct is None:
        return policy
    threshold = int(policy.get("window_pressure_pct", _WINDOW_PRESSURE_PCT_DEFAULT))
    # The same formula `ctx ladders` buckets on (ctx.proxywindow).
    factor = pressure_factor(pct, threshold)
    if factor is None:
        return policy
    tightened = dict(policy)
    tightened["max_inline_bytes"] = max(
        1, int(int(policy.get("max_inline_bytes", _MAX_INLINE_BYTES_DEFAULT)) * factor)
    )
    tightened["session_read_budget_bytes"] = max(
        1,
        int(
            int(policy.get("session_read_budget_bytes", _SESSION_READ_BUDGET_DEFAULT))
            * factor
        ),
    )
    tightened["max_tool_output_bytes"] = max(
        1,
        int(int(policy.get("max_tool_output_bytes", _MAX_TOOL_OUTPUT_BYTES_DEFAULT)) * factor),
    )
    tightened["_head_tail_max"] = max(1, int(_HEAD_TAIL_MAX * factor))
    # The checkpoint hint is about the window itself filling up, so it reads
    # the real window_pct; the budgets above follow the working budget.
    window_for_hint = pct if window_pct is None else window_pct
    checkpoint_hint = " (consider ctx checkpoint)" if window_for_hint >= 80 else ""
    if window_pct is None or abs(window_pct - pct) < 0.05:
        tightened["_window_note"] = f"{checkpoint_hint} [window {pct:g}% full — budgets tightened]"
    else:
        tightened["_window_note"] = (
            f"{checkpoint_hint} [working budget {pct:g}% full (window {window_pct:g}%)"
            " — budgets tightened]"
        )
    return tightened


# Wrappers that prefix another command; unwrap to classify the real program.
_WRAPPERS = {
    "env", "sudo", "doas", "nice", "nohup", "time", "stdbuf", "timeout",
    "command", "xvfb-run", "bwrap",
}
_BWRAP_TWO_ARG_FLAGS = {
    "--bind", "--ro-bind", "--dev-bind", "--bind-try", "--ro-bind-try",
    "--dev-bind-try", "--symlink", "--setenv", "--chmod", "--file",
    "--bind-data", "--ro-bind-data", "--userns-block-fd", "--info-fd",
    "--json-status-fd",
}
_BWRAP_ONE_ARG_FLAGS = {
    "--proc", "--dev", "--tmpfs", "--mqueue", "--dir", "--remount-ro",
    "--chdir", "--hostname", "--unsetenv", "--lock-file", "--sync-fd",
    "--seccomp", "--add-seccomp-fd", "--block-fd", "--uid", "--gid",
    "--perms", "--size", "--cap-add", "--cap-drop", "--args",
}

# Redirection-only tail: `cmd ... > file 2>&1` — console output proven small.
# Only `> file 2>&1` (dup AFTER the stdout redirect) and `&> file` prove
# both streams leave the console. `2>&1 > file` is NOT included: POSIX
# processes redirections left to right, so the dup targets the console and
# stderr still floods the transcript (SJ-EvidenceBench scenario F).
_REDIR_ALL_RE = re.compile(
    r"^(?P<cmd>[^|;&<>`$(){}\n\r]+?)\s*(?:>>?\s*(?P<t1>\S+)\s*2>&1|&>>?\s*(?P<t2>\S+))\s*$"
)


def _unwrap(argv: list[str]) -> list[str]:
    """Strip wrapper programs, env assignments, and their option arguments so
    classification sees the real command (defeats `env FOO=1 timeout 5 pytest`)."""
    return gate_policy.unwrap_argv(argv)


def _deny(reason: str) -> dict[str, str]:
    return {"decision": "deny", "reason": reason}


def _force_ask(reason: str) -> dict[str, str]:
    return {"decision": "force_ask", "reason": reason}


def _ctx_run_line(argv: list[str]) -> str:
    """The ``ctx run --`` line that runs ``argv``. ``ctx run --`` runs its
    words with no shell, but ``time`` first on a line is the shell's
    keyword, and with only ``-p`` or ``--`` after it (all bash's keyword
    takes) it may have no program behind it: ``ctx run -- time -p env -C
    sub cat big.log`` failed with "command not found: time" where GNU time
    is not installed. That ``time`` stays in front, and ctx run runs the
    rest (``time -p ctx run -- env -C sub cat big.log``). A ``time`` with
    an option only GNU time takes (``-f FMT``, ``-o FILE``) is that program,
    and ctx run runs it as typed. A ``!`` (the shell's, which negates the
    status) stays in front the same way, and ``NAME=VALUE`` words left
    first go behind an ``env`` that makes them: ``ctx run -- FOO=1 ...``
    would run a program named ``FOO=1``."""
    lead: list[str] = []
    while len(argv) > 1:
        if argv[0] == "!":
            lead.append("!")
            argv = argv[1:]
            continue
        if argv[0] != "time":
            break
        end = 1
        while end < len(argv) and argv[end] in ("-p", "--"):
            end += 1
            if argv[end - 1] == "--":
                break
        if not (end < len(argv) and (argv[end - 1] == "--" or not argv[end].startswith("-"))):
            break
        lead += argv[:end]
        argv = argv[end:]
    if argv and _ENV_ASSIGN_RE.match(argv[0]):
        argv = ["env", *argv]
    head = " ".join(lead) + " " if lead else ""
    return f"{head}ctx run -- {' '.join(shlex.quote(a) for a in argv)}"


def _remediation(argv: list[str]) -> str:
    return (
        "CTX_CONTEXT_GUARD: this command may emit unbounded output.\n"
        f"Run it as: {_ctx_run_line(argv)}\n"
        "Then use ctx search/get/stats on the returned handle."
    )


def _steering_allows(policy: dict[str, Any]) -> bool:
    return str(policy.get("steering", "auto")) in ("auto", "rewrite")


def _single_named_pytest(command: str) -> bool:
    """Whether ``command`` runs one explicit pytest node id.

    This is deliberately much narrower than "a pytest command": a file,
    directory, ``-k`` expression, or whole suite may be cheap sometimes but
    has no structural upper bound on work or output. A ``path::node`` target
    is the measured naive-friendly case. Shell expressions are excluded so
    the output-substitution safety net remains attached to one tool result.
    """
    try:
        if not command.strip() or _SHELL_META_RE.search(command):
            return False
        argv = _unwrap(shlex.split(command))
        if not argv:
            return False
        prog = os.path.basename(argv[0])
        if prog in ("python", "python3") and len(argv) >= 3 and argv[1] == "-m":
            argv = argv[2:]
            prog = os.path.basename(argv[0])
        if prog not in ("pytest", "py.test"):
            return False
        targets = [str(arg) for arg in argv[1:] if "::" in str(arg) and not str(arg).startswith("-")]
        return len(targets) == 1
    except Exception:
        return False


# ------------------------------------------------- eval teaching surface
# Measured gap (evals/eval-collapse-2026-07-18.md, finding 2): agents write
# raw `python3 << 'EOF'` heredocs / `python -c` chains instead of `ctx py`
# — 0/3 live adoption, because the verb has no teaching surface on this
# host. When such a command hits the guard, the remediation additionally
# teaches the collapse move. Teaching-only this wave: heredocs are NEVER
# auto-rewritten into `ctx py` (quoting hazards).
_EVAL_TEACH = (
    "Or collapse the chain: ctx py '<python script>' — the script becomes "
    "an addressable blob and only a bounded digest returns."
)

_RECORDS_TEACH = (
    "Or query the structured records directly: ctx q 'records <run:|blob:> "
    "--jsonl | group <field> | count' (or distinct/histogram) — bounded, "
    "typed, no re-parsing."
)

_PY_PROG_RE = re.compile(r"^python(3(\.\d+)?)?$")


def _eval_opportunity(command: str) -> bool:
    """True when ``command`` is a raw python invocation carrying inline code
    — a heredoc/herestring (``<<``) or a ``-c`` flag — i.e. the chain shape
    ``ctx py`` collapses. Conservative by construction: the program must
    be python/python3/python3.N after unwrapping, and ``-c`` counts only
    among python's own leading options (before ``-m``, ``--``, or a script
    path), so ``python3 -m pytest`` and ``python3 script.py`` never match."""
    if "python" not in command:
        return False
    try:
        argv = shlex.split(command)
    except ValueError:
        argv = command.split()
    argv = _unwrap(argv)
    if not argv or not _PY_PROG_RE.match(os.path.basename(argv[0])):
        return False
    if "<<" in command:
        return True
    for tok in argv[1:]:
        if tok.startswith("-c"):  # "-c" / "-c<code>"; long opts start "--", not "-c"
            return True
        if tok == "-m" or tok == "--":
            return False  # module mode: -c beyond here is not python's
        if not tok.startswith("-"):
            # Script path. An EPHEMERAL script (written to a temp/scratch
            # dir moments earlier, run once, never addressed) is the
            # measured real-world evasion of this detector: agents do
            # `cat > /tmp/.../x.py` then `python3 /tmp/.../x.py`
            # (eval-collapse doc, layer 2b — 0 ledger entries because both
            # halves individually looked innocent). Workspace-resident
            # scripts stay non-opportunities: they are addressable code.
            return tok.startswith("/tmp/") or "/scratchpad/" in tok
    return False


def _note_eval_opportunity(workspace_root: str | None, taught: bool) -> None:
    """Adoption telemetry for the eval teaching surface: append one JSON
    line to ``<workspace>/.ctx-session-reads/eval-adoption.jsonl``. This is
    the denominator of the measurement loop (actual ``ctx py`` use is
    counted in store telemetry as op="eval"). Fail-open by contract: any IO
    error counts nothing and never blocks a decision."""
    if not workspace_root:
        return
    try:
        import time

        ledger_dir = session_reads_dir(workspace_root)
        os.makedirs(ledger_dir, exist_ok=True)
        path = os.path.join(ledger_dir, "eval-adoption.jsonl")
        line = json.dumps(
            {"op": "eval_opportunity", "taught": taught, "ts": time.time()},
            sort_keys=True,
        )
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


# Record-transform shapes that ``ctx q`` (records/group/count/distinct/
# histogram) collapses (docs/SUBSTRATE.md M-K3): jq programs, sort|uniq -c
# (group+count), awk field projection, and count-after-filter. Conservative
# by construction — the shape must be unambiguous, so a bare `sort` or a
# plain `awk` script never matches. This is the DEMAND denominator that
# gates promoting further named projections into the algebra.
_UNIQ_C_RE = re.compile(r"\buniq\s+-\w*c")
_AWK_PROJECT_RE = re.compile(r"\bg?awk\s+.*\{\s*print\s+\$[0-9]")
_JQ_RE = re.compile(r"(^|[|;&]\s*)jq\b")


def _records_opportunity(command: str) -> bool:
    """True when ``command`` is a structured-record transform that a
    bounded ``ctx q`` pipeline expresses (a jq program, a sort|uniq -c
    group-count, or an awk field projection)."""
    if _JQ_RE.search(command):
        return True
    if _UNIQ_C_RE.search(command):
        return True
    if _AWK_PROJECT_RE.search(command):
        return True
    return False


def _note_records_opportunity(workspace_root: str | None, taught: bool) -> None:
    """Adoption telemetry for the records-transform surface: one JSON line
    to ``<workspace>/.ctx-session-reads/records-adoption.jsonl`` — the
    denominator against which ``ctx q records`` use (store telemetry
    op="q") is measured. Fail-open; never blocks a decision."""
    if not workspace_root:
        return
    try:
        import time

        ledger_dir = session_reads_dir(workspace_root)
        os.makedirs(ledger_dir, exist_ok=True)
        path = os.path.join(ledger_dir, "records-adoption.jsonl")
        line = json.dumps(
            {"op": "records_opportunity", "taught": taught, "ts": time.time()},
            sort_keys=True,
        )
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


_FAILURE_CURSOR_NAME = "failure-available.json"
# Matched against raw ledger bytes: both markers must appear on the SAME line,
# exactly as the original text scan required. ASCII-only, so byte matching is
# equivalent to text matching and cannot raise on a malformed UTF-8 ledger.
_PYTEST_FAMILY_MARK = b'"family": "pytest"'
_EMITTED_MARK = b"intervention_emitted"


def _failure_available(workspace_root: str | None) -> bool:
    """True when a test run has been captured this session, so the
    ``fails last | in-changed`` slice has data to return. False on any doubt,
    so the pytest collapse never fires blind.

    Incremental, not O(file). ``interventions.jsonl`` is strictly append-only
    and grows for the whole session; the original re-scanned it end to end on
    every call, which is O(N) per call and O(N²) over a session (measured: a
    50k-line / 5 MiB ledger with no pytest line cost 4.81 ms *per call*, and
    the miss case never short-circuits). Instead a cursor sidecar records how
    many bytes have been scanned and what was found, so each call reads only
    the bytes appended since the last one — linear over the session.

    The cursor is a pure derivation of the ledger and is used only when the
    ledger has evolved by pure append (size and mtime both non-decreasing);
    anything else falls back to a full scan. Deleting it is always safe, and
    every failure degrades to the plain full scan or to False."""
    if not workspace_root:
        return False
    ledger_dir = session_reads_dir(workspace_root)
    path = session_reads_dir(workspace_root, "interventions.jsonl")
    try:
        st = os.stat(path)
    except OSError:
        return False

    cursor_path = os.path.join(ledger_dir, _FAILURE_CURSOR_NAME)
    start = 0
    found = False
    try:
        with open(cursor_path, "rb") as fh:
            doc = json.loads(fh.read())
        prev_scanned = int(doc["scanned"])
        # Trust the cursor only under pure-append evolution.
        if (int(doc["size"]) <= st.st_size and int(doc["mtime_ns"]) <= st.st_mtime_ns
                and 0 <= prev_scanned <= st.st_size):
            start = prev_scanned
            found = bool(doc["found"])
    except Exception:
        start, found = 0, False

    if found:
        return True  # a captured failure is on record and cannot un-record

    scanned = start
    try:
        with open(path, "rb") as fh:
            if start:
                fh.seek(start)
            chunk = fh.read()
    except OSError:
        return False
    # Only whole lines are consumed; a partial trailing line (a concurrent
    # append caught mid-write) is left for the next call rather than split
    # across two scans, which could hide a match.
    cut = chunk.rfind(b"\n")
    if cut >= 0:
        for line in chunk[: cut + 1].splitlines():
            if _PYTEST_FAMILY_MARK in line and _EMITTED_MARK in line:
                found = True
                break
        scanned = start + cut + 1

    if scanned != start or found:
        try:
            tmp = os.path.join(
                ledger_dir,
                f"{_FAILURE_CURSOR_NAME}.{os.getpid()}.{os.urandom(4).hex()}",
            )
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "size": st.st_size, "mtime_ns": st.st_mtime_ns,
                    "scanned": scanned, "found": found,
                }, sort_keys=True))
            os.replace(tmp, cursor_path)
        except Exception:
            pass
    return found


_SKIP_DIRS = ("node_modules", "venv", "__pycache__", "dist", "build")
_SYMBOLS_SCAN_ENTRIES = 2000   # file budget, as before
_SYMBOLS_SCAN_DIRS = 500       # NEW: directory budget — os.walk had none


def _symbols_resolvable(workspace_root: str | None) -> bool:
    """Cheap check: can `ctx q refs` resolve symbols in this repo? True when a
    SCIP index is present or the tree has Python sources (ast/jedi handle
    those). Bounded scan; on a miss a symbol grep degrades to bounded content
    search, never to nothing. False on any doubt.

    Breadth-first, not ``os.walk``. The question is only "is there a ``.py``
    anywhere in this tree", and real repos answer it at depth 0-1 (``setup.py``
    at the root, ``src/``, ``tests/``). ``os.walk`` is depth-first: it descends
    fully into whichever subdirectory comes first and can spend the entire file
    budget inside one unrelated subtree — slower, and on a repo with a large
    non-Python subtree it could exhaust the budget and answer False for a repo
    that plainly has Python. A level-order scan reaches the shallow, decisive
    entries first, so it is both cheaper and more accurate.

    The old walk was also unbounded in *directories*: the 2000 budget counted
    only files, so a wide tree of near-empty directories was never cut off.
    A directory budget is enforced alongside the file budget now.
    """
    if not workspace_root:
        return False
    try:
        if (os.path.isfile(os.path.join(workspace_root, "index.scip"))
                or os.path.isfile(os.path.join(workspace_root, ".ctx", "index.scip"))):
            return True
        queue = [workspace_root]
        head = 0  # index cursor gives FIFO (level) order without an O(n) pop(0)
        files_seen = 0
        while head < len(queue):
            if head >= _SYMBOLS_SCAN_DIRS:
                return False
            directory = queue[head]
            head += 1
            try:
                entries = list(os.scandir(directory))
            except OSError:
                continue
            for entry in entries:
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if not entry.name.startswith(".") and entry.name not in _SKIP_DIRS:
                        queue.append(entry.path)
                    continue
                if entry.name.endswith(".py"):
                    return True
                files_seen += 1
                if files_seen > _SYMBOLS_SCAN_ENTRIES:
                    return False
    except Exception:
        return False
    return False


def _note_collapse(workspace_root: str | None, shape: str, rung: str) -> None:
    """Adoption telemetry for the replacement surface: one JSON line per
    substitution to ``<workspace>/.ctx-session-reads/collapse.jsonl`` — the
    numerator for 'loop-shapes collapsed'. Fail-open; never blocks."""
    if not workspace_root:
        return
    try:
        import time

        ledger_dir = session_reads_dir(workspace_root)
        os.makedirs(ledger_dir, exist_ok=True)
        with open(os.path.join(ledger_dir, "collapse.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(
                {"op": "collapse", "shape": shape, "rung": rung, "ts": time.time()},
                sort_keys=True) + "\n")
    except Exception:
        pass


def _note_guard_failure(
    workspace_root: str | None, *, op: str, stage: str, exc: BaseException
) -> None:
    """Signal for an INTERNAL guard/gate error: one JSON line to
    ``<workspace>/.ctx-session-reads/guard-failures.jsonl``.

    Internal errors used to be indistinguishable from a clean allow — the
    whole point of the fail-closed work is that a broken gate is now both
    bounded AND visible. ``stage`` names which part broke (input / policy /
    classify / normalize / digest / fallback-*), so a blanket "the guard
    failed" is never all an operator gets.

    Fail-open by contract (a telemetry write must never be the thing that
    blocks a tool call) and bounded (the detail is truncated)."""
    if not workspace_root:
        return
    try:
        import time

        ledger_dir = session_reads_dir(workspace_root)
        os.makedirs(ledger_dir, exist_ok=True)
        line = json.dumps(
            {
                "op": op,
                "stage": stage,
                "error": type(exc).__name__,
                "detail": str(exc)[:200],
                "ts": time.time(),
            },
            sort_keys=True,
        )
        with open(
            os.path.join(ledger_dir, _GUARD_FAILURE_LEDGER), "a", encoding="utf-8"
        ) as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _capture_command(command: str, bg: str = "") -> str:
    """The rewrite for a command the guard captures: ``ctx run``, then
    exactly what the agent typed.

    The original string is passed VERBATIM as one argument to ``ctx run
    --shell``, which runs it with ``-c`` in the same shell family the host's
    own shell tool uses (``ctx._proc.capture_shell``). It is never re-split
    into words and re-quoted: that was only correct for a command containing
    nothing the shell interprets, and it turned `cat *.txt` into a literal
    `*.txt`, a trailing `# comment` into three arguments, and a
    `FOO=bar cmd` prefix into a program name. Classification may parse the
    command; execution never depends on that parse.
    """
    return f"ctx run{bg}{_REWRITE_FLAGS} --shell -- " + shlex.quote(command)


def _deny_cmd(
    argv: list[str],
    policy: dict[str, Any],
    *,
    original: str | None = None,
    has_meta: bool = False,
) -> dict[str, Any]:
    """Command deny with remediation. Under rewrite steering, attach the
    substitution hint (layer 1): the agent's ORIGINAL command string, carried
    verbatim to ``ctx run --shell`` (see :func:`_capture_command`). The
    remediation names the program and its arguments, without the wrappers in
    front, unless one of them can change what the program reads
    (:func:`_grep_prefix_opaque`: ``env`` with an option such as ``-C DIR``,
    ``bwrap``): then it names the whole line, which ``ctx run --`` runs the
    same way."""
    decision: dict[str, Any] = _deny(_remediation(_remediation_words(argv, original)))
    if not _steering_allows(policy):
        return decision
    prog = os.path.basename(argv[0]) if argv else ""
    if prog in _NO_REWRITE_PROGS:
        return decision
    # A never-terminating command must not be steered into a blocking capture.
    bg = " --bg" if _follows_forever(argv) else ""
    del has_meta  # execution no longer depends on how the command parsed
    cmd = _capture_command(original if original else shlex.join(argv), bg)
    reason = _REWRITE_REASON
    if bg:
        reason = (
            "CTX_CONTEXT_GUARD: this follows output and never exits, so a "
            "foreground capture would block until the timeout. Backgrounded "
            "instead — it returns a job handle immediately; read a bounded "
            "tail with `ctx job <id>`, or collect it with `ctx job <id> --wait`."
        )
    decision["_rewrite"] = {"command": cmd, "reason": reason}
    return decision


def _remediation_words(argv: list[str], original: str | None) -> list[str]:
    """The words a deny's ``ctx run --`` line names for ``argv``: ``argv``,
    or the whole of ``original`` when the words in front of ``argv`` there
    can run it on other files (see :func:`_deny_cmd`). ``ctx run --`` runs
    its words with no shell, so leading assignments (``FOO=1 env -C sub
    cat big.log``) go behind an ``env`` that makes them: as typed, the line
    would run a program named ``FOO=1``."""
    if not original:
        return argv
    try:
        words = shlex.split(original)
    except ValueError:
        return argv
    cut = len(words) - len(argv)
    if cut > 0 and words[cut:] == argv and _grep_prefix_opaque(words[:cut]):
        return ["env", *words] if _ENV_ASSIGN_RE.match(words[0]) else words
    return argv


def _safety_deny_cmd(
    argv: list[str],
    policy: dict[str, Any],
    *,
    original: str | None = None,
    has_meta: bool = False,
) -> dict[str, Any]:
    """A repository-committed deny is never eligible for input substitution."""
    decision = _deny_cmd(argv, policy, original=original, has_meta=has_meta)
    decision.pop("_rewrite", None)
    decision["_safety"] = "1"
    return decision


def _inplace_text_edit_in(stripped: str) -> bool:
    """Conservative token scan for an in-place sed/awk-family invocation
    anywhere in a compound expression. False positives only force_ask."""
    try:
        toks = shlex.split(stripped)
    except ValueError:
        return False
    for j, t in enumerate(toks):
        prog = os.path.basename(t)
        if prog in _TEXT_TOOLS and _text_tool_inplace(prog, toks[j:]):
            return True
    return False


def _text_tool_inplace(prog: str, argv: list[str]) -> bool:
    """Does this sed/awk-family invocation mutate files in place?

    sed: ``-i``/``-i.bak`` (possibly clustered, e.g. ``-ni``) or
    ``--in-place[=suffix]``. awk family: gawk's ``-i inplace`` /
    ``--include=inplace``. False positives only force_ask — safe."""
    rest = argv[1:]
    if prog == "sed":
        for a in rest:
            if a == "--in-place" or a.startswith("--in-place="):
                return True
            if not a.startswith("--") and _SED_INPLACE_RE.match(a):
                return True
        return False
    for j, a in enumerate(rest):
        if a in ("-i", "--include") and j + 1 < len(rest) and rest[j + 1].startswith("inplace"):
            return True
        if a.startswith("--include=inplace") or a.startswith("-iinplace"):
            return True
    return False


def _shell_chars(stripped: str):
    """The characters the shell itself interprets, quote-aware.

    Yields ``(index, char)`` for every character outside quotes, and for a
    ``$`` or backtick inside double quotes (substitutions still execute
    there). Raises ValueError on an unterminated quote. The one scanner both
    the chain splitter and :func:`_single_invocation` use.
    """
    index = 0
    quote = None
    while index < len(stripped):
        char = stripped[index]
        if quote:
            if char == quote:
                quote = None
            elif char == "\\" and quote == '"':
                index += 1
            elif quote == '"' and char in '$`':
                yield index, char
        elif char in "\"'":
            quote = char
        else:
            yield index, char
        index += 1
    if quote:
        raise ValueError("unterminated quote")


#: Shell characters that can start a second program, redirect into one, or
#: open a subshell: sequencing, pipes, background, redirection, grouping,
#: substitution, line breaks, and escapes (conservatively).
_SECOND_PROGRAM_CHARS = frozenset(";&|<>(){}`\n\r\\")


def _single_invocation(command: str) -> bool:
    """Is the WHOLE command one program invocation?

    Quoted operators are arguments (``ctx run -- sh -c 'a && b'``,
    ``ctx search 'a|b'``); unquoted ones, and ``$(``/backticks even inside
    double quotes, make a second program possible, so the answer is no.
    Unparseable quoting is also no (the safe side).
    """
    try:
        for index, char in _shell_chars(command.strip()):
            if char in _SECOND_PROGRAM_CHARS:
                return False
            if char == "$" and command.strip()[index + 1:index + 2] in ("(", "{"):
                return False
    except ValueError:
        return False
    return True


def _split_simple_chain(stripped: str) -> list[str] | None:
    """Split ``a; b && c`` into segments when the only metacharacters present
    are the separators ``;``, ``&&``, ``||``. Returns None when any other
    metacharacter (``| > < ` $ ( ) { } \\`` or a lone ``&``) remains in a
    segment, so pipelines and substitutions never take this path."""
    parts = []
    start = 0
    skip_to = -1
    try:
        for index, char in _shell_chars(stripped):
            if index < skip_to:
                continue
            quoted_subst = char in "$`" and _in_double_quotes(stripped, index)
            if quoted_subst:
                return None  # Double-quoted substitutions still execute in the shell.
            if char == ";" or stripped[index:index + 2] in {"&&", "||"}:
                parts.append(stripped[start:index].strip())
                start = index + (1 if char == ";" else 2)
                skip_to = start
                continue
            if _SHELL_META_RE.search(char):
                return None
    except ValueError:
        return None
    if not parts:
        return None
    parts.append(stripped[start:].strip())
    return [part for part in parts if part]


def _in_double_quotes(stripped: str, at: int) -> bool:
    """Is position ``at`` inside a double-quoted span? (quote-aware, bounded)"""
    quote = None
    index = 0
    while index < at:
        char = stripped[index]
        if quote:
            if char == quote:
                quote = None
            elif char == "\\" and quote == '"':
                index += 1
        elif char in "\"'":
            quote = char
        index += 1
    return quote == '"'


#: ctx's own MCP server, exactly as each host names it. Registered as
#: ``ctx-harness`` by the Codex/Antigravity plugin manifests and
#: ``ctx.mcp_hosts.SERVER`` (Hermes sanitizes the hyphen to ``ctx_harness``),
#: as ``ctx`` by ``ctx agent`` (``ctx.agent.MCP_SERVER``), and by Claude
#: Code's plugin scoping as ``plugin_ctx-harness_ctx``. Not a prefix: an
#: MCP server named ``ctxfoo`` is somebody else's.
_CTX_MCP_SERVERS = frozenset({"ctx", "ctx-harness", "ctx_harness",
                              "plugin_ctx-harness_ctx", "plugin_ctx_harness_ctx",
                              "plugin_ctx-harness_ctx-harness"})
_CTX_MCP_TOOL_NAMES = frozenset({"ctx", "ctx_edit"})


def _ctx_mcp_servers() -> frozenset[str]:
    extra = os.environ.get("CTX_MCP_SELF_SERVERS", "")
    if not extra:
        return _CTX_MCP_SERVERS
    added = {tok.strip() for tok in extra.split(",") if tok.strip()}
    return _CTX_MCP_SERVERS | added if added else _CTX_MCP_SERVERS


def _is_ctx_mcp_tool(name: str) -> bool:
    if name == "ctx":  # the ctx-owned Antigravity SDK host's own tool
        return True
    servers = _ctx_mcp_servers()
    if name.startswith("mcp__"):
        server, sep, tool = name[5:].partition("__")
        return bool(sep and tool) and server in servers
    if name.startswith("mcp_"):
        body = name[4:]
        for tool in _CTX_MCP_TOOL_NAMES:
            suffix = "_" + tool
            if body.endswith(suffix) and body.removesuffix(suffix) in servers:
                return True
    return False


def _is_ctx_mcp_call(payload: dict[str, Any]) -> bool:
    """True if this hook payload invokes ctx's own MCP server (directly or via
    a generic ``call_mcp_tool`` dispatcher)."""
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "")
    if _is_ctx_mcp_tool(tool_name):
        return True
    if tool_name != "call_mcp_tool":
        return False
    args = payload.get("tool_input") or payload.get("toolInput") or {}
    if not isinstance(args, dict):
        return False
    server = str(
        args.get("ServerName")
        or args.get("server_name")
        or args.get("serverName")
        or args.get("server")
        or ""
    )
    if server not in _ctx_mcp_servers():
        return False
    target_tool = str(
        args.get("ToolName")
        or args.get("tool_name")
        or args.get("toolName")
        or args.get("tool")
        or args.get("name")
        or ""
    )
    return not target_tool or target_tool in _CTX_MCP_TOOL_NAMES


def _which(name: str) -> str | None:
    """PATH lookup with ``os`` only (``shutil`` is off the hot path)."""
    for d in os.environ.get("PATH", "").split(os.pathsep):
        cand = os.path.join(d or ".", name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _self_ctx_paths() -> set[str]:
    """Real paths of the ctx executable this hook is running as."""
    out: set[str] = set()
    try:
        if sys.argv and sys.argv[0] and os.path.basename(sys.argv[0]) in ("ctx", "ctx.exe"):
            out.add(os.path.realpath(sys.argv[0]))
    except Exception:
        pass
    try:
        if sys.executable:
            out.add(os.path.realpath(os.path.join(os.path.dirname(sys.executable), "ctx")))
    except Exception:
        pass
    try:
        found = _which("ctx")
        if found:
            out.add(os.path.realpath(found))
    except Exception:
        pass
    try:
        extra = os.environ.get("CTX_EXTRA_SELF_PATHS", "")
        if extra:
            for item in extra.split(os.pathsep):
                item = item.strip()
                if item:
                    out.add(os.path.realpath(os.path.expanduser(item)))
        rewrite_bin = os.environ.get("CTX_REWRITE_BIN", "").strip()
        if rewrite_bin and rewrite_bin != "ctx":
            out.add(os.path.realpath(os.path.expanduser(rewrite_bin)))
    except Exception:
        pass
    return out


def _is_ctx_invocation(command: str | None, cwd: str | None = None) -> bool:
    """Is this whole command exactly one invocation of the real ctx?

    One invocation: no shell construct that could run a second program
    (:func:`_single_invocation`). The real ctx: the bare name ``ctx`` (what
    the rewrites emit and the host resolves on its PATH), or a path or
    ``<python> -m ctx`` that resolves to the ctx/interpreter this hook is
    running as. A file merely named ``ctx`` elsewhere (``./fake/ctx``) is
    not, and neither is a command that re-points PATH first.
    """
    if not command or not _single_invocation(command):
        return False
    try:
        raw = shlex.split(command)
    except ValueError:
        return False
    if any(t.startswith("PATH=") or re.match(r"[A-Za-z_]\w*=", t) or os.path.basename(t) == "env" for t in raw[: len(raw) - len(_unwrap(raw))]) or any(t.startswith("PATH=") for t in raw):
        return False
    argv = _unwrap(raw)
    if not argv:
        return False
    tok = argv[0]
    if tok == "ctx":
        return True
    base = os.path.basename(tok)
    if base in ("ctx", "ctx.exe"):
        path = tok if os.path.isabs(tok) else os.path.join(cwd or os.getcwd(), tok)
        return os.path.realpath(path) in _self_ctx_paths()
    if base.startswith("python") and argv[1:4] in (["-P", "-m", "ctx"], ["-I", "-m", "ctx"]):
        path = tok if os.sep in tok else (_which(tok) or "")
        return bool(path) and os.path.realpath(path) == os.path.realpath(sys.executable)
    return False



#: GNU grep's short options that take a value (grep.c ``short_options``, the
#: letters followed by ``:``; checked against grep 3.11). A short cluster ends
#: at the first of them, and the rest of the word, or else the next word, is
#: its value: ``-ec`` is ``-e c`` (the pattern "c"), ``-C3`` is context 3.
_GREP_SHORT_VALUED = frozenset("ABCDXdefm")
#: The ones that take none. A digit is a context length (``-3`` is ``-C 3``).
_GREP_SHORT_FLAGS = frozenset("0123456789EFGHILPRTUVZabchilnoqrsuvwxyz")
#: GNU grep's long options: name -> (0 no value, 1 a value, 2 an optional
#: ``=value``; the short letter it sets, or its own name). Aliases share one
#: entry, so an abbreviation matching only aliases (``--colo``) resolves and
#: one matching two different options (``--files-with``) is grep's own error.
_GREP_LONG: dict[str, tuple[int, str]] = {
    "after-context": (1, "A"), "basic-regexp": (0, "G"), "before-context": (1, "B"),
    "binary": (0, "U"), "binary-files": (1, "binary-files"), "byte-offset": (0, "b"),
    "color": (2, "color"), "colour": (2, "color"), "context": (1, "C"), "count": (0, "c"),
    "dereference-recursive": (0, "R"), "devices": (1, "D"), "directories": (1, "d"),
    "exclude": (1, "exclude"), "exclude-dir": (1, "exclude-dir"),
    "exclude-from": (1, "exclude-from"), "extended-regexp": (0, "E"), "file": (1, "f"),
    "files-with-matches": (0, "l"), "files-without-match": (0, "L"),
    "fixed-regexp": (0, "F"), "fixed-strings": (0, "F"),
    "group-separator": (1, "group-separator"), "help": (0, "help"),
    "ignore-case": (0, "i"), "include": (1, "include"), "initial-tab": (0, "T"),
    "invert-match": (0, "v"), "label": (1, "label"), "line-buffered": (0, "line-buffered"),
    "line-number": (0, "n"), "line-regexp": (0, "x"), "max-count": (1, "m"),
    "no-filename": (0, "h"), "no-group-separator": (0, "no-group-separator"),
    "no-ignore-case": (0, "no-ignore-case"), "no-messages": (0, "s"), "null": (0, "Z"),
    "null-data": (0, "z"), "only-matching": (0, "o"), "perl-regexp": (0, "P"),
    "quiet": (0, "q"), "recursive": (0, "r"), "regexp": (1, "e"), "silent": (0, "q"),
    "text": (0, "a"), "unix-byte-offsets": (0, "u"), "version": (0, "V"),
    "with-filename": (0, "H"), "word-regexp": (0, "w"),
}
#: Options after which grep prints at most one line per file, or nothing: a
#: count (``-c``), the name of a file that matches (``-l``) or does not
#: (``-L``), or only an exit status (``-q``). A cap on matches changes that
#: answer -- ``grep -m 25 -c`` counts to 25 -- so such a grep runs as typed.
_GREP_ONE_LINE_PER_FILE = frozenset("clLq")
#: Trailing context: ``-A``, ``-C`` and ``-NUM`` (each digit is a letter of
#: grep's). With ``-m`` grep stops selecting at the cap but still prints the
#: lines after the last match as context, a matching one included, labelled
#: ``-`` as if it did not match. Such a grep is captured whole, not capped.
#: Leading context (``-B``) ends before the last match: it keeps the cap.
_GREP_TRAILING_CONTEXT = frozenset("AC0123456789")
#: Options whose value is a file grep reads besides its operands: patterns
#: (``-f``/``--file``) and names to skip (``--exclude-from``, which no
#: abbreviation of ``--file`` can reach: ``--fi``/``--fil`` are ambiguous).
_GREP_READS_FILE = frozenset({"f", "exclude-from"})
#: Options after which grep reads no file at all and prints fixed text.
_GREP_FIXED_TEXT = frozenset({"help", "V"})
#: Options after which ``-m`` no longer bounds what grep prints: ``-o``
#: prints every match of a selected line on a line of its own (one line
#: holding 200,000 matches is 200,000 lines), ``-z`` ends a record at a NUL
#: rather than a newline (a text file is one record, printed whole), and
#: ``-a`` (``--binary-files=text``, checked by value) prints a binary
#: file's bytes, whose "lines" have no expected length, where grep would
#: print one "binary file matches" line. ``-B`` is bounded by its value
#: (:func:`_grep_print_lines`). The bytes of the lines ``-m`` bounds are
#: checked apart (:func:`_grep_bytes_bounded`).
_GREP_UNBOUNDED_BY_M = frozenset("oza")


def _grep_parse(argv: list[str], posix: bool = False
                ) -> tuple[set[str], dict[str, str], list[str], list[str]] | None:
    """How GNU grep reads ``argv[1:]`` (getopt_long, options and operands in
    any order until ``--``; with ``posix``, as under ``POSIXLY_CORRECT``,
    options only until the first operand): the options it sets, by short
    letter or long name; the value each valued one got last; the operands
    in order; and every file a valued option reads (:data:`_GREP_READS_FILE`,
    each ``-f`` of several, ``-`` for standard input). None for a line grep
    itself rejects: an unknown or ambiguous option, a missing value, a value
    on an option that takes none."""
    opts: set[str] = set()
    values: dict[str, str] = {}
    operands: list[str] = []
    reads: list[str] = []
    args = argv[1:]
    i = 0
    while i < len(args):
        word = args[i]
        i += 1
        if word == "--":
            operands.extend(args[i:])
            break
        if word.startswith("--"):
            name, eq, value = word[2:].partition("=")
            spec = _GREP_LONG.get(name)
            if spec is None:
                specs = {s for full, s in _GREP_LONG.items() if full.startswith(name)}
                if len(specs) != 1:
                    return None
                spec = specs.pop()
            takes, key = spec
            if eq and not takes:
                return None
            if takes == 1 and not eq:
                if i >= len(args):
                    return None
                value, i = args[i], i + 1
            opts.add(key)
            if eq or takes == 1:
                values[key] = value
                if key in _GREP_READS_FILE:
                    reads.append(value)
            continue
        if word.startswith("-") and word != "-":
            for j in range(1, len(word)):
                letter = word[j]
                if letter in _GREP_SHORT_VALUED:
                    value = word[j + 1:]
                    if not value:
                        if i >= len(args):
                            return None
                        value, i = args[i], i + 1
                    opts.add(letter)
                    values[letter] = value
                    if letter in _GREP_READS_FILE:
                        reads.append(value)
                    break
                if letter not in _GREP_SHORT_FLAGS:
                    return None
                opts.add(letter)
            continue
        operands.append(word)
        if posix:
            operands.extend(args[i:])  # `grep PAT FILE -c`: -c is a second file
            break
    return opts, values, operands, reads


def _grep_reads(argv: list[str]) -> list[str]:
    """The files a grep line reads, as grep itself parses it (abbreviations,
    clusters, a value glued to its letter): the pattern and ``--exclude-from``
    files and the file operands, either way an option after an operand may
    be read (:func:`_grep_single_file`), standard input (``-``) left out.
    Empty for a line grep rejects (the caller's own parse judges that)."""
    out: list[str] = []
    for posix in (False, True):
        parsed = _grep_parse(argv, posix=posix)
        if parsed is None:
            return []
        opts, _values, operands, reads = parsed
        for name in reads + (operands if opts & {"e", "f"} else operands[1:]):
            if name != "-" and name not in out:
                out.append(name)
    return out


def _grep_prefix_opaque(prefix: list[str]) -> bool:
    """Whether the words in front of grep (what :func:`_unwrap` strips) can
    run it on a file other than the one the hook resolves: ``env`` with an
    option (``--chdir=DIR``/``-C DIR`` moves it, ``-S`` re-splits its words;
    the others, such as ``-i`` or ``-u NAME``, are not modelled and count the
    same; :func:`_unwrap` takes the value of ``-C``, ``-u`` and ``-a`` with
    them, in every spelling, so the program is the word after it) or
    ``bwrap`` (binds and ``--chdir`` remap what a path names), and ``sudo``
    or ``doas`` with an option (``sudo -D DIR`` moves it, ``-R DIR`` changes
    its root, ``-i`` runs it from the target user's home; the rest are not
    modelled and count the same). Assignments, ``timeout``, ``time``,
    ``nice`` and the other wrappers leave the directory alone and run as
    typed in front of the cap. Used for any program's deny and unknown-bound
    remediation too (:func:`_remediation_words`)."""
    env = False
    for word in prefix:
        base = os.path.basename(word)
        if base == "bwrap":
            return True
        if base in ("env", "sudo", "doas"):
            env = True
        elif env and word.startswith("-"):
            return True
    return False


def _grep_single_file(command: str, words: list[str], argv: list[str],
                      cwd: str | None) -> tuple[set[str], str] | None:
    """``(options, file)`` for a grep whose one operand is an existing regular
    file and that does not recurse, as grep itself parses the line; None for
    anything else (no file, standard input -- an operand ``-``, or ``-`` as
    the value of ``-f``/``--exclude-from`` --, several files, a directory,
    recursion, ``--help``/``-V`` (fixed text, no file read), a line grep
    rejects, no cwd to resolve a relative name against, words in front of
    grep that can make it read another file, a line grep reads two ways, a
    line the shell would not pass to grep as these words). The options may
    still name a pattern or ``--exclude-from`` file
    (:data:`_GREP_READS_FILE`): the read rule judges that one
    (:func:`_reader_operands`), and the one-line allow does not vouch for
    such a line.
    ``words`` is the ``shlex`` split of ``command``, ``argv`` what
    :func:`_unwrap` left of it.

    The words are the shell's only where :func:`_word_ends` says so: an
    unquoted glob, ``~`` or ``#`` is expanded or dropped before grep runs.
    With a file literally named ``*.log`` beside 500 others, the parse sees
    one file, and ``grep -c worker *.log`` prints 501 counts.

    An option after an operand is read two ways: as an option by default,
    as a file under ``POSIXLY_CORRECT``, so ``grep PAT FILE -c`` is a count
    or two files and every matching line. Whether it is set is not on the
    line: an outer ``sh -c`` prefix, an earlier ``export`` in a terminal the
    host keeps, the host's own environment. So such a line is not vouched
    for either way; it is captured whole."""
    if _grep_prefix_opaque(words[:len(words) - len(argv)]) or _word_ends(command, words) is None:
        return None
    parsed = _grep_parse(argv)
    if parsed is None or parsed != _grep_parse(argv, posix=True):
        return None
    opts, values, operands, reads = parsed
    if opts & ({"r", "R"} | _GREP_FIXED_TEXT) or values.get("d", "read") not in ("read", "skip"):
        return None
    files = operands if opts & {"e", "f"} else operands[1:]
    if len(files) != 1:
        return None
    name = files[0]
    if name == "-" or "-" in reads:
        return None  # standard input, not a file named `-`: it may never end
    if os.path.isabs(name):
        probe = name
    elif cwd:
        probe = os.path.join(cwd, name)
    else:
        return None
    return (opts, name) if os.path.isfile(probe) else None


def _word_ends(command: str, words: list[str]) -> list[int] | None:
    """The offset in ``command`` just past each of its words, when the shell
    passes on exactly ``words`` (the ``shlex`` split the hook classified);
    None when it would not. ``command`` has no ``$``, backquote, backslash
    or operator (``_SHELL_META_RE`` routes those elsewhere), so a word is
    plain text and quoted text up to a blank. A word the shell would expand
    (an unquoted ``*``, ``?``, ``[`` or ``~``) or drop (a ``#`` comment) is
    not one the hook has seen, and a quote left open is not a command."""
    found: list[str] = []
    ends: list[int] = []
    i, n = 0, len(command)
    while i < n:
        if command[i] in " \t":
            i += 1
            continue
        if command[i] == "#":
            return None
        text: list[str] = []
        while i < n and command[i] not in " \t":
            ch = command[i]
            if ch in "'\"":
                close = command.find(ch, i + 1)
                if close < 0:
                    return None
                text.append(command[i + 1:close])
                i = close + 1
            elif ch in "*?[~":
                return None
            else:
                text.append(ch)
                i += 1
        found.append("".join(text))
        ends.append(i)
    return ends if found == words else None


def _grep_single_file_rewrite(command: str, raw: list[str], argv: list[str],
                              one: tuple[set[str], str] | None) -> tuple[str, str] | None:
    """``(capped, count)`` for ``grep [flags] PATTERN FILE`` over exactly one
    existing file, no recursion, and no existing ``-m`` cap: ``command`` as
    typed with ``-m 25`` inserted after the word grep, and with ``-c`` there
    instead (the line that counts every match the cap leaves out). ``raw``
    is the ``shlex`` split of ``command``, ``argv`` what :func:`_unwrap`
    left of it, ``one`` :func:`_grep_single_file` for the line. Anything
    ambiguous returns None (generic path: captured whole, as typed).

    Never for a grep that prints at most one line per file (count, list,
    quiet): the cap would change its answer and bounds nothing. Never with
    trailing context (:data:`_GREP_TRAILING_CONTEXT`), and the caller makes
    none where ``-m`` does not bound the lines grep prints (``-o``, ``-z``,
    ``-a``, a long ``-B``: :func:`_grep_m_bounds_output`) or their bytes (a
    long line: :func:`_grep_bytes_bounded`). The cap reaches only
    the shapes the word test below accepts, and only when grep's own parse
    agrees on the file: ``-ec PAT F`` is the pattern "c" over two files,
    not a count of PAT in F. The words in front of grep (``LC_ALL=C``,
    ``timeout 5``, ``sudo``) and every word after it run as typed: the line
    is never rebuilt from the parse, which dropped them and re-quoted the
    rest."""
    if one is None or one[0] & (_GREP_ONE_LINE_PER_FILE | _GREP_TRAILING_CONTEXT | {"m"}):
        return None
    for a in argv[1:]:
        if a.startswith("-") and not a.startswith("--") and ("r" in a[1:] or "R" in a[1:]):
            return None  # an r anywhere in a short word (`-dread`): as before
    positional = [a for a in argv[1:] if not a.startswith("-")]
    if len(positional) != 2 or positional[1] != one[1]:
        return None  # a value given as its own word (`-A 3`) lands here: captured
    ends = _word_ends(command, raw)
    if ends is None:
        return None
    at = ends[len(raw) - len(argv)]  # just past the word grep
    head, tail = command[:at], command[at:]
    return f"{head} -m {_GREP_MATCH_CAP}{tail}", f"{head} -c{tail}"


def _grep_print_lines(argv: list[str], matches: int) -> int | None:
    """The most lines this grep prints when it stops at ``matches`` selected
    lines, as grep parses ``argv``; None where ``-m`` does not bound them
    (an option in :data:`_GREP_UNBOUNDED_BY_M`, ``--binary-files=text``, a
    ``-B`` that is not a decimal count). Leading context (``-B N``,
    ``--before-context=N``, the last one given) adds N lines before each
    selected one, and grep prints its group separator (``--``, or the
    ``--group-separator`` text) on a line of its own between groups that do
    not touch: up to ``matches - 1`` more lines, none with
    ``--no-group-separator``. Trailing context and the one-line forms are
    the caller's to judge."""
    parsed = _grep_parse(argv)
    if parsed is None:
        return None
    opts, values = parsed[0], parsed[1]
    if opts & _GREP_UNBOUNDED_BY_M or values.get("binary-files") == "text":
        return None
    if "B" not in opts:
        return matches
    before = values.get("B", "")
    if not (before.isascii() and before.isdigit()):
        return None
    return matches * (int(before) + 1) + (max(0, matches - 1) if _grep_separates(opts, values) else 0)


def _grep_separates(opts: set[str], values: dict[str, str]) -> bool:
    """Whether grep prints a group separator line between context groups:
    unless ``--no-group-separator`` is given and no ``--group-separator``
    (the parse does not keep their order, so both count as separated)."""
    return "no-group-separator" not in opts or "group-separator" in values


def _grep_m_bounds_output(argv: list[str], line_max: int) -> bool:
    """Whether a match cap of :data:`_GREP_MATCH_CAP` selected lines bounds
    the lines this grep prints to ``line_max`` (the head/tail cap, 400):
    :func:`_grep_print_lines` for 25 matches. With ``-B N`` that is 25
    groups of N + 1 lines and the 24 separators between them, so N is at
    most 14 at 400 (15 with ``--no-group-separator``). ``grep -m 1 -B 100000
    019999 big.log`` prints the 20,000 lines before its one match. Lines
    only: the bytes are :func:`_grep_bytes_bounded`'s."""
    lines = _grep_print_lines(argv, _GREP_MATCH_CAP)
    return lines is not None and lines <= line_max


def _grep_own_cap(argv: list[str]) -> int | None:
    """grep's own ``-m``/``--max-count`` (the last one given, as grep takes
    it) when it stops grep at :data:`_GREP_MATCH_CAP` selected lines or
    fewer: a count in decimal digits (``-m -1`` is no limit at all); else
    None."""
    parsed = _grep_parse(argv)
    value = parsed[1].get("m") if parsed is not None else None
    if not value or not (value.isascii() and value.isdigit()):
        return None
    return int(value) if int(value) <= _GREP_MATCH_CAP else None


#: The most bytes of a file the hook reads to bound what a capped grep over
#: it prints (:func:`_grep_bytes_bounded`). A larger file is not read, and
#: its grep is not proven bounded: it is captured whole.
_GREP_SCAN_MAX = 4 * 1024 * 1024
#: grep's ``--color`` values that print no escape sequences.
_GREP_NO_COLOR = frozenset({"never", "no", "none"})


def _lines_within(path: str, width: int) -> bool:
    """Whether every line of the regular file at ``path`` is at most
    ``width`` bytes long, its newline included (grep prints a last line
    that has none with one). Read in chunks of 1 MiB, and only a file of at
    most :data:`_GREP_SCAN_MAX` bytes: False for a larger one, one that grows
    past that while it is read, one that is not a regular file (opened
    non-blocking, so a FIFO put in its place never blocks the hook) or one
    that cannot be read. Each step looks for the last newline in the next
    ``width`` bytes, so a step moves on by about ``width`` bytes whatever
    the lines hold: a 4 MiB file takes about 1 ms at a width of 600 bytes
    and 10 ms at 35."""
    import stat as _stat

    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode) or st.st_size > _GREP_SCAN_MAX:
            return False
        run = seen = 0  # run: the bytes of the line the last chunk ended in
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                return run + 1 <= width if run else True
            seen += len(chunk)
            if seen > _GREP_SCAN_MAX:
                return False
            end = chunk.find(b"\n", 0, max(0, width - run))
            if end < 0:
                if len(chunk) >= width - run:
                    return False
                run += len(chunk)
                continue
            at = end + 1
            while at + width <= len(chunk):
                end = chunk.rfind(b"\n", at, at + width)
                if end < 0:
                    return False
                at = end + 1
            last = chunk.rfind(b"\n", at)
            run = len(chunk) - (last + 1 if last >= 0 else at)
    except OSError:
        return False
    finally:
        os.close(fd)


def _grep_bytes_bounded(argv: list[str], name: str, cwd: str | None, matches: int,
                        byte_max: int) -> bool:
    """Whether a grep that stops at ``matches`` selected lines prints at most
    ``byte_max`` bytes (the host's ``max_inline_bytes``) of its one file,
    ``name`` (:func:`_grep_single_file`), relative to ``cwd``. ``-m``
    bounds lines, not bytes: ``grep -m 1 foo bundle.min.js`` prints the
    whole of a 2 MB file whose one line holds foo.

    The lines grep prints (:func:`_grep_print_lines`, ``-B`` context
    included) are distinct lines of the file, so their text is at most the
    file's size, and at most their number times the longest line; each also
    carries what grep puts in front of it (``-H`` the name, ``-n`` a line
    number, ``-b`` an offset, ``-T`` padding and a tab), and each separator
    line its text (``--group-separator=SEP``, counted in bytes as the name
    is: ``€`` is three). The size alone can keep the bound; otherwise a file of
    at most :data:`_GREP_SCAN_MAX` bytes is read to check that no line is
    longer than its share of what is left (:func:`_lines_within`). A larger
    file, or one that cannot be read, is not proven. Nor is a line with
    ``--color`` other than never: escape sequences around every match."""
    parsed = _grep_parse(argv)
    lines = _grep_print_lines(argv, matches)
    if parsed is None or lines is None:
        return False
    if lines == 0:
        return True  # -m 0: grep stops before it selects a line
    opts, values = parsed[0], parsed[1]
    if "color" in opts and values.get("color") not in _GREP_NO_COLOR:
        return False
    if not os.path.isabs(name) and not cwd:
        return False  # where grep opens it is not known
    path = name if os.path.isabs(name) else os.path.join(cwd or "", name)
    try:
        size = os.stat(path).st_size
    except OSError:
        return False
    # The selected lines and their context; _grep_print_lines checked -B.
    selected = matches * (int(values["B"]) + 1 if "B" in opts else 1)
    digits = max(4, len(str(size + 1)))  # -T pads a number to 4 columns
    prefix = ((len(os.fsencode(name)) + 1 if "H" in opts else 0)
              + (digits + 1) * (("n" in opts) + ("b" in opts)) + ("T" in opts))
    separator = values.get("group-separator", "--")  # bytes, as for the name
    separators = (lines - selected) * (len(os.fsencode(separator)) + 1)
    fixed = selected * prefix + separators
    if size + 1 + fixed <= byte_max:
        return True
    width = (byte_max - fixed) // selected  # the longest line the budget takes
    return width > 0 and size <= _GREP_SCAN_MAX and _lines_within(path, width)


def _grep_cap_note(command: str, count: str, inverted: bool = False) -> str:
    """What the cap leaves out, and how to get it: one line, so it is never
    shortened as a lesson already taught (:func:`_decay_taught_reason`). How
    many it leaves out is not known until grep runs; ``count`` prints it.
    Worded by selected line, not output line: with ``-B`` grep prints more
    than 25 lines for 25 selected ones (a short ``-B`` only: with a long
    one, ``-o``, ``-z`` or ``-a`` the line is not capped,
    :func:`_grep_m_bounds_output`, nor where 25 lines may be too many bytes,
    :func:`_grep_bytes_bounded`). Grep selects the
    matching lines, or with ``-v`` (``inverted``) the ones that do not
    match, and ``-m`` and ``-c`` count those: the note names them so."""
    if inverted:
        lines, line, every = "lines that do not match", "line that does not match", "All of them"
    else:
        lines, line, every = "matching lines", "matching line", "Every match"
    return (f"CTX_CONTEXT_GUARD: with -m {_GREP_MATCH_CAP} grep stops after "
            f"{_GREP_MATCH_CAP} {lines}, and any later ones are not shown. Count "
            f"every {line}: `{count}`. {every}, with an address: "
            f"`ctx run --shell -- {shlex.quote(command)}`")


#: Fields a nested ``toolCall`` object carries, and the flat names the rest
#: of this module reads.
_TOOL_CALL_FIELDS = (("name", "tool_name"), ("args", "tool_input"), ("id", "tool_use_id"),
                     ("result", "tool_response"), ("output", "tool_response"),
                     ("response", "tool_response"))


def _normalize_payload(payload: Any) -> dict[str, Any]:
    """Accept every payload shape a host sends, at the dialect boundary.

    Live Antigravity CLI (``agy`` 1.5.5) nests the call as
    ``{"hookEventName": ..., "toolCall": {"name", "id", "args"}, "cwd", ...}``
    rather than the flat ``tool_name``/``tool_input`` (or camelCase
    ``toolName``/``toolInput``) this module reads. Without lifting it, every
    real Antigravity call classified as a nameless tool and was allowed:
    ``cat huge.log`` passed the guard. The nested fields are lifted to their
    flat names; a flat field already present is never overwritten. Pure; any
    non-dict becomes ``{}``.
    """
    if not isinstance(payload, dict):
        return {}
    call = payload.get("toolCall")
    if not isinstance(call, dict):
        call = payload.get("tool_call")
    if not isinstance(call, dict):
        return payload
    out = dict(payload)
    present = {
        "tool_name": ("tool_name", "toolName"),
        "tool_input": ("tool_input", "toolInput"),
        "tool_use_id": ("tool_use_id", "toolUseId"),
        "tool_response": _RESPONSE_KEYS_FLAT,
    }
    for src, dst in _TOOL_CALL_FIELDS:
        if src in call and not any(k in out for k in present[dst]):
            out[dst] = call[src]
    if "hook_event_name" not in out and isinstance(out.get("hookEventName"), str):
        out["hook_event_name"] = out["hookEventName"]
    return out


# Every top-level key a tool result may arrive under (see _RESPONSE_KEYS,
# which adds the bare "content"; a nested call's own "content" is not lifted).
_RESPONSE_KEYS_FLAT = ("tool_response", "toolResponse", "tool_output", "toolOutput",
                       "output", "result")


def _ancestor_workspace(start: str) -> str:
    """The workspace containing ``start``, by the same markers
    ``ctx.workspace.resolve_workspace`` uses after explicit and hook paths:
    the nearest ancestor with ``ctx.toml`` or ``.git`` (stopping at the
    nearest ``.git`` boundary so an ancestor checkout's uncommitted
    ``ctx.toml`` cannot hijack a nested linked git worktree), else the
    nearest ancestor with ``.agents/``, else ``start`` itself. A host reports
    the shell's current directory as ``cwd``; taking it for the workspace put
    ledgers, policy and the confinement root in whatever subdirectory the
    agent had cd'd into."""
    here = os.path.abspath(start)
    chain = []
    cur = here
    for _ in range(64):
        chain.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    for d in chain:
        if os.path.isfile(os.path.join(d, "ctx.toml")):
            return d
        git_marker = os.path.join(d, ".git")
        if os.path.isdir(git_marker) or os.path.isfile(git_marker):
            return d
    for d in chain:
        if os.path.isdir(os.path.join(d, ".agents")):
            return d
    return here


def _resolve_workspace_root(payload: dict[str, Any]) -> str | None:
    """Longest containing workspacePath match against Cwd/Path/TargetFile
    (SPEC §5.1 rule 2). Never depends on the hook process CWD."""
    tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
    probe = None
    for key in ("Cwd", "cwd", "Path", "path", "TargetFile", "target_file", "file_path"):
        v = tool_input.get(key) or payload.get(key)
        if isinstance(v, str) and v:
            probe = v
            break
    ws_paths = (
        payload.get("workspacePaths")
        or payload.get("workspace_paths")
        or payload.get("workspaces")
        or []
    )
    if isinstance(ws_paths, str):
        ws_paths = [ws_paths]
    if not ws_paths:
        # Never derive workspace_root from untrusted model-controlled tool_input;
        # fall back strictly to trusted host-provided payload["cwd"].
        start = payload.get("cwd")
        return _ancestor_workspace(start) if isinstance(start, str) and start else None
    if probe:
        probe_abs = os.path.abspath(probe)
        best = None
        for wp in ws_paths:
            wp_abs = os.path.abspath(str(wp))
            if probe_abs == wp_abs or probe_abs.startswith(wp_abs + os.sep):
                if best is None or len(wp_abs) > len(best):
                    best = wp_abs
        if best:
            return best
    return os.path.abspath(str(ws_paths[0])) if len(ws_paths) == 1 else None


_AGY_SCHEMA_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
#: Names a tool schema has no reason to carry. Such a file is asked about
#: even under the schema directory (the outside-root rule's answer).
_AGY_SCHEMA_SECRETISH = re.compile(
    r"(?i)(token|secret|credential|passw|private|cookie|session|auth|"
    r"id_(rsa|dsa|ecdsa|ed25519)|(^|[._-])keys?([._-]|$)|\.pem)")


def _agy_mcp_schema_read(payload: dict[str, Any], path_str: str) -> bool:
    """Is this read_file agy loading an MCP tool's schema?

    agy 1.5.5 loads MCP tools lazily: the model reads
    ``<appDataDir>/mcp/<server>/<tool>.json`` with read_file before calling
    the tool (observed live: the ctx server's own ``ctx.json``). That path is
    outside the workspace, so the outside-root rule asked for it, and a
    headless run refused it, which made every MCP tool unusable. It is the
    host's tool-definition file (the "schema" kind, exempt everywhere), so
    it passes. ``appDataDir`` is taken from the payload's
    ``artifactDirectoryPath`` (``<appDataDir>/brain/<conversationId>``).
    """
    art = payload.get("artifactDirectoryPath")
    if not isinstance(art, str) or not art or not path_str.endswith(".json"):
        return False
    app = os.path.dirname(os.path.dirname(os.path.normpath(art)))
    if os.path.basename(os.path.dirname(os.path.normpath(art))) != "brain":
        return False
    mcp = _physical_path(app, "mcp")
    target = _physical_path(None, path_str)
    if mcp is None or target is None or not target.startswith(mcp + os.sep):
        return False
    # Exactly <server>/<tool>.json, the shape agy writes (live listing:
    # mcp/ctx-harness_ctx-harness/ctx.json); no hidden or nested parts.
    parts = os.path.relpath(target, mcp).split(os.sep)
    return (len(parts) == 2 and all(_AGY_SCHEMA_PART.match(x) for x in parts)
            and not any(_AGY_SCHEMA_SECRETISH.search(x) for x in parts)
            and not _is_secret_path(target, None))


def _path_outside(path_str: str, workspace_root: str | None) -> bool:
    """Is ``path_str`` (relative to this process's directory) outside the
    workspace, where :func:`_physical_path` places it? A path it cannot
    place is outside."""
    if not workspace_root:
        return False
    p = _physical_path(None, path_str)
    if p is None:
        return True
    root = os.path.abspath(os.path.realpath(workspace_root))
    return not (p == root or p.startswith(root + os.sep))


def classify_command(
    command: str, policy: dict[str, Any], _depth: int = 0, *, cwd: str | None = None,
    part: bool = False, shctx: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Classify a command, then abbreviate any lesson already taught.

    The guard has ~20 places that build remediation prose, and each one used to
    re-send its full explanation every time. Replaying this repo's own
    transcripts found sessions the harness made *worse* (128 -> 439 tokens,
    -243%) purely from repeated advice. Decay is applied here, once, so every
    builder inherits it instead of 20 of them each remembering to.

    ``part`` marks one part of a compound command (``_compound_verdict``):
    the standalone-only rules for text readers, git listings and globbed
    ``ls`` do not apply to it, so a pipeline keeps the verdict it had.

    ``shctx`` is what earlier parts of the same command established for this
    one (literal variable assignments, ``for`` lists, a ``cd``): the read
    rule resolves operands with it."""
    decision = _classify_command_inner(command, policy, _depth, cwd=cwd, part=part,
                                       shctx=shctx)
    if decision.pop("_compound", None):
        return decision
    text = command
    found: list[dict[str, Any]] = []
    if _SHELL_META_RE.search(command):
        # One part under shell syntax (`for f in a b; do cat "$f"; done`
        # splits to the loop body): judge that part, with the command's own
        # literal `for` lists. The substitutions in the body of its
        # here-document are judged after it (_body_part_asks).
        from ctx.shsplit import split_spans

        stripped = command.strip(_SH_BLANKS)
        body: list[bool] = []
        groups: list[tuple[int, int] | None] = []
        fed: list[bool] = []
        spans = split_spans(stripped, body, None, groups, fed)
        main = [k for k, in_body in enumerate(body) if not in_body]
        if spans and len(main) < len(spans):
            found = _body_part_asks(stripped, spans, body, groups, policy, _depth, cwd, shctx,
                                    _fed_parts(fed))
        if spans and len(main) == 1:
            text = spans[main[0]][0]
            if shctx is None:
                start = _shell_context_start(stripped, cwd, None, spans, _fed_parts(fed))
                shctx = _shell_context_at(start, main[0], spans[main[0]][1])
            # The one part of a loop, group or subshell (`for i in 1; do
            # bash -o pipefail -c ...; done`) is checked as it is on a line
            # of its own: a shell script ctx cannot judge is put to you.
            part_words = _part_program(text) if text != stripped else None
            opaque = _opaque_script_ask(text, part_words[1]) if part_words else None
            if opaque is not None and not (decision.get("_safety") or _is_safety_ask(decision)
                                           or decision.get("decision") == "deny"):
                decision = opaque
    out = _apply_read_rule(decision, text, policy, cwd, shctx)
    if not part:
        out = _wrapped_line_ask(command, out, policy, cwd, shctx) or out
    out.pop("_user_allow", None)
    return _with_body_asks(out, found) if found else out


def _body_part_asks(stripped: str, spans: list[tuple[str, int, int]], body: list[bool],
                    groups: list[tuple[int, int] | None], policy: dict[str, Any],
                    _depth: int, cwd: str | None, shctx: dict[str, Any] | None,
                    fed: frozenset[int] = frozenset()) -> list[dict[str, Any]]:
    """The answers of the substitutions in the bodies of ``stripped``'s
    here-documents (``cat <<EOF`` with ``$(cat ../f)`` in the body) that
    count for the line: a Read-rule ask (outside, lost directory) and a
    safety answer (a secret, a device, a rule the repo committed), and a
    shell whose script ctx cannot find or split (``$(bash -o pipefail -c
    ...)``). The shell runs each before the program reads the body. Whether
    the line is captured, and whether ctx vouches for it, stays its
    command's answer: a body that only prints (``$(date)``, ``$(git log
    -1)``) changes nothing. A read only a lost directory makes the hook ask
    about is left as 1.9.0 left it (:func:`_lost_read`)."""
    ctx = _shell_context_start(stripped, cwd, shctx, spans, fed)
    dirs = _BodyDirs(stripped, spans, groups, cwd, shctx, fed)
    out: list[dict[str, Any]] = []
    for index, (seg, start, _end) in enumerate(spans):
        ctx = _shell_context_at(ctx, index, start)
        if body[index]:
            d = classify_command(seg, policy, _depth + 1, cwd=cwd, part=True,
                                 shctx=dirs.at(index, ctx))
            if _lost_read(d):
                pass  # where only the directory is lost: unjudged, as in 1.9.0
            elif d.get("_read_rule") or _is_safety_ask(d) or d.get("_opaque_script"):
                out.append(d)
        dirs.step(index)
        ctx = _shell_context_step(ctx, seg, index, stripped)
    return out


#: The keys of a line's walk through its here-document scripts
#: (:func:`_script_moves`), which a body's own walk does not take.
_SCRIPT_WALK_KEYS = frozenset({"script_owners", "script_moves", "script_at", "line_dir",
                               "script_lost"})


class _BodyDirs:
    """Where each substitution in a here-document's body runs, for the
    directory: a subshell that starts where the command the body belongs to
    runs, and follows its own flat list (``cat <<EOF`` with ``$(cd .. &&
    cat f)`` reads ../f). That start is the line's own when no part before
    the body names a directory word or runs one of
    :data:`_DIR_LOST_PROGS`, and lost otherwise (``cd sub && cat <<EOF``).
    ``groups`` are the substitutions' offsets per span, as
    :func:`ctx.shsplit.split_spans` gives them."""

    def __init__(self, stripped: str, spans: list[tuple[str, int, int]],
                 groups: list[tuple[int, int] | None], cwd: str | None,
                 shctx: dict[str, Any] | None, fed: frozenset[int] = frozenset()) -> None:
        self.stripped, self.spans, self.groups, self.fed = stripped, spans, groups, fed
        self.start = _shell_context_start(stripped, cwd, shctx)
        self.moved = bool(self.start.get("cwd_lost"))
        self.group: tuple[int, int] | None = None
        self.ctx: dict[str, Any] = {}
        self.text = ""
        self.first = 0

    def at(self, index: int, line: dict[str, Any]) -> dict[str, Any]:
        """The context body span ``index`` sees; ``line`` is the one the
        line's own walk gives it (its variables and ``for`` lists)."""
        group = self.groups[index]
        if group is None:
            return line
        if group != self.group:
            self.group, self.first = group, index
            self.text = self.stripped[group[0]:group[1]]
            spans = [(seg, s - group[0], e - group[0]) for k, (seg, s, e)
                     in enumerate(self.spans) if self.groups[k] == group]
            ctx = {k: v for k, v in line.items() if k not in _SCRIPT_WALK_KEYS}
            ctx.update(cwd=self.start["cwd"], cwd_log=self.start["cwd_log"],
                       cwd_lost=self.moved, dir_gone=self.start["dir_gone"],
                       pending=False, parts=(), scopes=())
            layout = _dir_layout(self.text, spans)
            if layout is None:
                ctx["cwd_lost"] = True
            else:
                ctx["parts"] = layout
            self.ctx = ctx
        self.ctx = _shell_context_at(self.ctx, index - self.first, self.spans[index][1])
        return self.ctx

    def step(self, index: int) -> None:
        """Move past span ``index``: a body span moves its own subshell, and
        a part of the line that may move the directory loses the start of
        every body after it."""
        seg, start, end = self.spans[index]
        if self.groups[index] is not None and self.groups[index] == self.group:
            self.ctx = _shell_context_step(self.ctx, seg, index - self.first, self.text)
            return
        text = self.stripped[start:end]
        word = _command_word(text)
        if word is None or _mentions_dir(text) or _runs_unseen(text, word, index in self.fed):
            self.moved = True


def _fed_parts(fed: list[bool]) -> frozenset[int]:
    """The indices of the parts flagged in ``fed`` (``split_spans``)."""
    return frozenset(k for k, flag in enumerate(fed) if flag)


def _lost_read(d: dict[str, Any]) -> bool:
    """Whether ``d`` is the Read rule's ask about a path read where the hook
    cannot name the directory (_LOST_DIR_READ_REASON), with nothing worse:
    in a here-document body's substitution, or in the script of a shell
    that is not named plainly (``env bash <<EOF``), it is left unjudged, as
    1.9.0 left the whole body, so a line that reads inside the workspace
    gets no new question."""
    return bool(d.get("_read_rule")) and str(d.get("reason") or "").startswith(_LOST_READ_HEAD)


def _with_body_asks(out: dict[str, Any], found: list[dict[str, Any]]) -> dict[str, Any]:
    """The command's own answer ``out`` with the answers of the
    substitutions in its here-document bodies (:func:`_body_part_asks`):
    a safety answer stands (the command's own first), and Read-rule asks
    are joined as a compound's are (:func:`_merge_read_asks`)."""
    if out.get("_safety") or "CTX_CONTEXT_GUARD: in-place" in str(out.get("reason") or ""):
        return out
    safety = [d for d in found if not d.get("_read_rule")]
    if safety:
        return safety[0]
    if _is_safety_ask(out) and not out.get("_read_rule"):
        return out
    reads = list(found)
    base = out
    if out.get("_read_rule"):
        reads.append(out)
        base = out.get("_base") or dict(DECISION_ALLOW)
    merged = _merge_read_asks(base, reads)
    return out if merged is None else merged


def _lesson_key(reason: str) -> str:
    """A stable name for the lesson a reason teaches: its headline, not the
    command it happened to be about."""
    head = reason.strip().splitlines()[0] if reason.strip() else ""
    head = head.replace("CTX_CONTEXT_GUARD:", "").strip()
    return " ".join(head.split()[:6]).rstrip(".,")


def _decay_taught_reason(decision: dict[str, Any], workspace_root: str | None) -> None:
    """Drop teaching prose already sent this session, keeping the verdict line.

    Scope is deliberately narrow: only a decision that *allows* the call while
    rewriting it. That is transparent usability steering — the command runs,
    just in bounded form. Safety-class outcomes (secret paths, workspace
    escape, committed deny_commands) are deny/force_ask and are therefore
    untouched by construction, which is what the rule-7 invariant in
    tests/test_safety_invariant.py requires: no adaptive state may reword a
    safety denial, however many times it fires."""
    if workspace_root is None or not isinstance(decision, dict):
        return
    if decision.get("_safety") or not decision.get("_rewrite"):
        return
    try:
        from ctx.engagement import note_taught
    except Exception:
        return
    for holder in (decision, decision.get("_rewrite")):
        if not isinstance(holder, dict):
            continue
        reason = holder.get("reason")
        if not isinstance(reason, str) or "\n" not in reason:
            continue  # already one line: nothing to save
        try:
            if note_taught(workspace_root, _lesson_key(reason)):
                continue  # first time: teach it in full
            holder["reason"] = reason.splitlines()[0].strip()
        except Exception:
            continue


def _ctx_run_inner(argv: list[str]) -> list[str]:
    """The command ``ctx run [flags] [--] <argv>`` will execute, or ``[]``:
    the words from the first one that is not one of ctx run's own options
    or their values (argparse hands it and every word after it to the
    command, ``--cwd`` included), or after a ``--`` that ends them.
    ``--shell '<string>'`` is split like the shell would; a string the shell
    would reject, or an option ctx run does not have, yields ``[]`` (the
    guard then has nothing to judge, and ``ctx run`` itself reports the
    error)."""
    at = _ctx_run_command_at(argv) if len(argv) >= 3 and argv[1] == "run" else None
    if at is None:
        return []
    inner = argv[at:]
    shell = any(_long_option(w, _CTX_RUN_FLAGS)[0] == "shell" for w in argv[2:at])
    if shell and len(inner) == 1:
        try:
            inner = shlex.split(inner[0])
        except ValueError:
            return []
    return inner


def _ctx_run_command_at(argv: list[str]) -> int | None:
    """Index in ``argv`` (``ctx run ...``) of the first word of the command
    ctx run runs: past its own options (:data:`_CTX_RUN_VALUED` with their
    values, :data:`_CTX_RUN_FLAGS`, in every spelling argparse takes) and a
    ``--`` that ends them. None when a word there is no option of ctx run
    (it refuses the line)."""
    i = 2
    while i < len(argv):
        word = argv[i]
        if word == "--":
            return i + 1
        if not word.startswith("-") or word == "-":
            return i
        full, eq, _value = _long_option(word, _CTX_RUN_VALUED)
        if full is not None:
            i += 1 if eq else 2
            continue
        if word != "-h" and _long_option(word, _CTX_RUN_FLAGS)[0] is None:
            return None
        i += 1
    return len(argv)


def _names_secret_path(argv: list[str], cwd: str | None) -> bool:
    """Does any path-shaped argument name a secret-bearing file?

    One predicate for every door: the plain command path and the
    ``cmd > file 2>&1`` shortcut both consult it, so a new early return
    cannot quietly skip the guarantee again. Restricted to arguments shaped
    like paths, because the secret regex alone matches the bare WORD
    "secrets", which is a sentence, not a file.
    """
    for _arg in argv[1:]:
        if _arg.startswith("-"):
            continue
        _p = _arg.replace("\\", "/")
        if "/" not in _p and "." not in _p and not _SECRET_BARE_RE.match(_p):
            continue
        if _is_secret_path(_p, cwd):
            return True
    return False


def _secret_path_force_ask() -> dict[str, str]:
    d = _force_ask(
        "CTX_CONTEXT_GUARD: secret-bearing path. Reading it requires "
        "an explicit user-visible permission step; it is excluded "
        "from automatic capture."
    )
    # Safety class: a part of a pipeline or chain (`cat .env | wc -l`) keeps
    # this answer for the whole command. Without the mark the compound rule
    # read `cat` as an inert filter and captured the whole line.
    d["_safety"] = "1"
    return d


# Container-engine invocations that reach past the workspace confinement.
# The table is headlong's docker broker denylist (privileged containers,
# host namespaces, host devices, the engine socket, bind mounts from
# outside the workspace), applied here as a safety-class force_ask: the
# command is not wrong, it is a decision the user has to see. Same class,
# same door discipline, as secret-bearing paths -- the plain command, the
# ``> file 2>&1`` shortcut, chain segments and ``ctx run --`` all consult
# it. ``docker`` is also in _UNBOUNDED_CMDS, so a plain ``docker run`` still
# gets the volume-class deny-with-remediation; this check comes first because
# the remediation for a deny is ``ctx run -- <same argv>``, and a privileged
# container is not made acceptable by capturing its output.
_CONTAINER_PROGS = {"docker", "podman", "nerdctl"}
_HOST_NS_FLAGS = {"--pid", "--network", "--net", "--ipc", "--uts", "--userns", "--cgroupns"}
_CAP_ESCAPE = {"ALL", "SYS_ADMIN", "CAP_SYS_ADMIN", "CAP_ALL", "SYS_PTRACE", "CAP_SYS_PTRACE"}
_ENGINE_SOCKET_MARKS = ("docker.sock", "podman.sock", "containerd.sock")


def _bind_source_escape(src: str, cwd: str | None) -> str | None:
    """Why a bind-mount SOURCE reaches outside the workspace, or None."""
    if not src:
        return None
    if any(src.endswith(m) or f"{m}:" in src for m in _ENGINE_SOCKET_MARKS) or "/run/docker" in src:
        return "the container engine socket is mounted"
    if cwd:
        src = src.replace("${PWD}", cwd).replace("$PWD", cwd).replace("$(pwd)", cwd)
    if src.startswith("$"):
        return "a bind mount from a shell variable the guard cannot resolve"
    if src.startswith("~"):
        src = os.path.expanduser(src)
    if not src.startswith(("/", ".")):
        return None  # a named volume, not a host path
    if not cwd:
        # No workspace to confine to: only an absolute host root is certain.
        return "the host filesystem root is bind-mounted" if src.rstrip("/") == "" else None
    absolute = src if os.path.isabs(src) else os.path.join(cwd, src)
    if _path_outside(absolute, cwd):
        return "a bind mount from outside the workspace"
    return None


def _container_escape(argv: list[str], cwd: str | None) -> str | None:
    """The first container-escape surface in a docker/podman/nerdctl argv,
    as a short reason fragment, or None. Pure over argv; the only I/O is
    path resolution for bind-mount sources."""
    if not argv or os.path.basename(argv[0]) not in _CONTAINER_PROGS:
        return None
    toks = argv[1:]
    for i, tok in enumerate(toks):
        flag, has_eq, inline = tok.partition("=")
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        value = inline if has_eq else nxt
        if tok == "--privileged":
            return "a privileged container"
        if flag in _HOST_NS_FLAGS and value == "host":
            return f"a host namespace ({flag}=host)"
        if flag == "--device":
            return "a host device is passed through"
        if flag == "--cap-add" and value.upper() in _CAP_ESCAPE:
            return f"capability {value.upper()} is added"
        if flag in ("-v", "--volume"):
            why = _bind_source_escape(value.split(":", 1)[0], cwd)
            if why:
                return why
        if flag == "--mount":
            fields = dict(kv.split("=", 1) for kv in value.split(",") if "=" in kv)
            src = fields.get("source") or fields.get("src") or ""
            if fields.get("type", "volume") == "bind" or any(m in src for m in _ENGINE_SOCKET_MARKS):
                why = _bind_source_escape(src, cwd)
                if why:
                    return why
    return None


def _container_escape_force_ask(why: str) -> dict[str, str]:
    return _force_ask(
        f"CTX_CONTEXT_GUARD: container escape surface — {why}. It reaches past "
        "the workspace confinement; running it requires an explicit "
        "user-visible permission step."
    )


#: Programs whose part in a compound command ctx can vouch for: they read,
#: filter or print, or change only the shell's own state. A capture that
#: runs them as a side effect runs nothing the agent would need approval
#: for. Anything else that alone is merely "not ctx's business" (an allow
#: such as `git push`) keeps the whole command away from capture.
_INERT_PARTS = frozenset({
    "true", "false", ":", "test", "[", "[[", "echo", "printf", "pwd", "cd",
    "head", "tail", "wc", "cat", "grep", "egrep", "fgrep", "rg", "ls", "sort",
    "uniq", "cut", "tr", "nl", "column", "fold", "fmt", "rev", "tac", "paste",
    "comm", "expand", "unexpand", "basename", "dirname", "realpath", "date",
    "seq", "sleep", "jq", "tee", "set", "export", "exit", "return", "wait",
    "shift", "unset", "local", "declare", "typeset", "readonly", "alias",
    "unalias", "read", "shopt", "diff", "cmp", "stat", "file",
})
#: git subcommands that only read (no form of them writes).
_GIT_READ_SUBCOMMANDS = frozenset({
    "status", "log", "diff", "show", "blame", "ls-files", "grep", "rev-parse",
    "describe", "shortlog", "whatchanged", "cat-file", "ls-tree", "rev-list",
})
#: ctx verbs that only read: vouched as a part. `ctx run` and friends run
#: arbitrary commands and are not.
_CTX_READ_VERBS = frozenset({
    "stats", "get", "search", "q", "diff", "show", "outline", "refs", "doctor",
    "coverage", "jobs", "ladders", "status", "help", "--help", "--version",
})
_ASSIGN_ONLY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[[^\]]*\])?\+?=")
#: find primaries that act on what they find.
_FIND_ACTIONS = frozenset({"-delete", "-exec", "-execdir", "-ok", "-okdir",
                           "-fprint", "-fprint0", "-fprintf", "-fls"})


def _find_acts(argv: list[str]) -> bool:
    return bool(argv) and os.path.basename(argv[0]) == "find" and any(
        a in _FIND_ACTIONS for a in argv[1:])


def _vouched(prog: str, argv: list[str]) -> bool:
    """Can a capture run this allowed part as a side effect? Only a part
    that reads, prints or sets shell state: the inert table, the bounded
    table (less the two that create files), the span registry's read-only
    entries, and a bare assignment."""
    if prog in _INERT_PARTS or (prog in _BOUNDED_CMDS and prog not in ("mkdir", "touch")):
        return True
    if all(_ASSIGN_ONLY_RE.match(w) for w in argv):
        return True
    if prog == "ctx":
        return len(argv) > 1 and argv[1] in _CTX_READ_VERBS
    try:
        if classify_command_span(argv) == SPAN_ALLOW:
            return True
        return prog == "git" and git_subcommand(argv)[0] in _GIT_READ_SUBCOMMANDS
    except Exception:
        return False


#: ctx verbs that only read but that capture does not take in (as in
#: 1.9.0): joined to a captured part they need no question
#: (:func:`_needs_no_question`). ``job`` counts without the options that
#: act on the job or call the decider (:data:`_CTX_JOB_ACTING`).
_CTX_QUIET_VERBS = frozenset({"view", "map", "job"})
_CTX_JOB_ACTING = ("kill", "announce", "until")
#: git subcommands that only read in the form named here (``git notes
#: list``, ``git submodule status``, ``git bisect log``).
_GIT_QUIET_SUBS = {"notes": "list", "submodule": "status", "bisect": "log"}
#: git's options before the subcommand that change nothing it reads.
_GIT_QUIET_GLOBALS = frozenset({"--no-pager", "-P", "--no-optional-locks",
                                "--no-replace-objects", "--literal-pathspecs"})
#: ``git branch`` and ``git tag`` options that list: flags, options whose
#: value is the next word or after ``=``, and filters whose commit is
#: optional (``--contains`` alone means HEAD). A filter or ``--list`` makes
#: every operand a pattern; without one an operand names a branch or tag
#: to make.
_GIT_LIST_FLAGS = frozenset({"--list", "--ignore-case", "--no-color", "--color",
                             "--no-column", "--column", "--omit-empty", "--no-abbrev",
                             "--abbrev"})
_GIT_BRANCH_FLAGS = frozenset({"--all", "--remotes", "--verbose", "--show-current"})
_GIT_LIST_VALUED = frozenset({"--sort", "--format", "--points-at"})
_GIT_LIST_FILTERS = frozenset({"--contains", "--no-contains", "--merged", "--no-merged"})
#: ``git config`` options that read, those that only shape what it
#: prints, and the file options whose value is judged as a path.
_GIT_CONFIG_READS = frozenset({"--get", "--get-all", "--get-regexp", "--list", "-l"})
_GIT_CONFIG_SHAPES = frozenset({"--local", "--worktree", "--show-origin", "--show-scope",
                                "--null", "-z", "--name-only"})
#: Programs a ``find -exec`` may run on what it finds without a question:
#: they print counts, sums, names or metadata of what they are handed ...
_FIND_EXEC_COUNTERS = frozenset({
    "wc", "md5sum", "sha1sum", "sha224sum", "sha256sum", "sha384sum", "sha512sum",
    "b2sum", "cksum", "stat", "file", "ls", "du", "dirname", "basename", "realpath",
    "readlink", "echo"})
#: ... or what it holds (as ``find -exec`` alone, run as typed). Their
#: first operand is a pattern or a filter when no option gives one.
_FIND_EXEC_PRINTERS = frozenset({"cat", "head", "tail", "grep", "egrep", "fgrep", "jq"})
#: Options that make one of those read a file it is not handed, follow a
#: file forever, recurse, or write: the -exec is not judged then.
_FIND_EXEC_BANNED = {
    "wc": ("--files0-from",), "du": ("--files0-from", "-X", "--exclude-from", "-L",
                                     "--dereference"),
    "md5sum": ("-c", "--check"), "sha1sum": ("-c", "--check"),
    "sha224sum": ("-c", "--check"), "sha256sum": ("-c", "--check"),
    "sha384sum": ("-c", "--check"), "sha512sum": ("-c", "--check"),
    "b2sum": ("-c", "--check"), "file": ("-f", "--files-from", "-m", "--magic-file",
                                         "-C", "--compile"),
    "tail": ("-f", "-F", "--follow"),
    "grep": ("-f", "--file", "-r", "-R", "--recursive", "--dereference-recursive",
             "--exclude-from", "-d", "--directories"),
    "jq": ("-f", "--from-file", "-L", "--slurpfile", "--rawfile", "--arg", "--argjson",
           "--args", "--jsonargs", "--seq", "--stream"),
}
_FIND_EXEC_BANNED["egrep"] = _FIND_EXEC_BANNED["fgrep"] = _FIND_EXEC_BANNED["grep"]


def _in_workspace(path: str | None, root: str | None) -> bool:
    """Whether the physical ``path`` lies in the workspace ``root``."""
    if not path or not root:
        return False
    top = _real_root(root)
    return path == top or path.startswith(top + os.sep)


def _literal_word(word: str) -> bool:
    """Whether ``word``, quotes taken out, names one path as written: no
    expansion, glob, brace or tilde the shell could still apply."""
    return bool(word) and not any(c in word for c in "$`*?[{~\\")


def _place_in_workspace(at: str, word: str, root: str | None) -> str | None:
    """``word`` joined to the directory ``at`` and resolved as the kernel
    opens it, when it is literal and lies in the workspace and is not a
    secret by name or by where it resolves; else None."""
    if not _literal_word(word):
        return None
    p = _physical_path(at, word)
    if p is None or not _in_workspace(p, root) or _read_path_class(p, root) is not None:
        return None
    return p


def _quiet_output(words: list[str], at: str, root: str | None) -> bool | None:
    """For a part's words (:func:`_shell_words`): None when one of its
    redirections reads (``<``, a here-document) or writes where the hook
    cannot vouch for it; else whether it has any output redirection. A
    stream may go to another descriptor (``2>&1``), to ``/dev/null``, or
    into a file in the workspace that is not a secret and not one of ctx's
    or git's own (``ctx.toml``, ``.git``)."""
    redirected = False
    i = 0
    while i < len(words):
        m = _redirect_at(words, i)
        if not m:
            i += 1
            continue
        desc, op, rest = m.group(1), m.group(2), m.group(3)
        target = rest or (words[i + 1] if i + 1 < len(words) else "")
        i += 1 if rest else 2
        if desc.startswith("{") or op not in (">", ">>", ">|", ">&"):
            return None
        redirected = True
        if op == ">&" and (target.isdigit() or target == "-"):
            continue
        if target == "/dev/null" and _physical_path(None, "/dev") == "/dev":
            continue
        if _mentions_root_marker(target) or _place_in_workspace(at, target, root) is None:
            return None
    return redirected


def _git_query(argv: list[str], at: str, root: str | None) -> bool:
    """Whether ``argv`` (git, unwrapped) only reads the repository: ``branch``
    with ``--show-current`` or only listing options, ``tag`` listing,
    ``stash list``/``show``, ``remote`` (``-v``, ``get-url``, ``show -n``,
    which asks no server), ``config`` with ``--get``/``--get-all``/
    ``--get-regexp``/``--list`` or one name (a ``--file`` in the
    workspace; not ``--global`` or ``--system``), ``worktree list``,
    ``notes list``, ``submodule status``, ``bisect log``, ``clean -n``,
    ``apply --check``, ``merge-base``, ``check-ignore``, ``name-rev``,
    ``count-objects`` and ``var``. A ``-C DIR`` must stay in the
    workspace; any other option before the subcommand (``-c``,
    ``--git-dir``) is not judged."""
    i = 1
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] in _GIT_QUIET_GLOBALS:
            i += 1
            continue
        if argv[i] != "-C" or i + 1 >= len(argv):
            return False
        moved = _place_in_workspace(at, argv[i + 1], root)
        if moved is None:
            return False
        at, i = moved, i + 2
    if i >= len(argv):
        return False
    sub, rest = argv[i], argv[i + 1:]
    if any(w.startswith("--output") for w in rest):
        return False
    if sub in ("branch", "tag"):
        return _git_lists(sub, rest)
    if sub == "stash":
        return bool(rest) and rest[0] in ("list", "show")
    if sub == "remote":
        while rest and rest[0] in ("-v", "--verbose"):
            rest = rest[1:]
        if not rest:
            return True
        if rest[0] == "get-url":
            return all(w in ("--push", "--all") or not w.startswith("-") for w in rest[1:])
        return rest[0] == "show" and "-n" in rest[1:]
    if sub == "config":
        return _git_config_reads(rest, at, root)
    if sub == "worktree":
        return bool(rest) and rest[0] == "list" and all(
            w in ("--porcelain", "-v", "--verbose", "-z") for w in rest[1:])
    if sub in ("notes", "submodule", "bisect"):
        # `git submodule` alone is its status.
        return (rest[:1] == [_GIT_QUIET_SUBS[sub]]
                or (sub == "submodule" and not [w for w in rest if not w.startswith("-")]
                    and all(w in ("--quiet", "-q", "--cached", "--recursive") for w in rest)))
    if sub == "clean":
        # A dry run, whatever else it is given; -i asks on the terminal.
        return any(w == "--dry-run" or (w[:1] == "-" and w[1:2] != "-" and "n" in w)
                   for w in rest) and not any(
            w == "--interactive" or (w[:1] == "-" and w[1:2] != "-" and "i" in w) for w in rest)
    if sub == "apply":
        return "--check" in rest and "--apply" not in rest
    return sub in ("merge-base", "check-ignore", "name-rev", "count-objects", "var")


def _git_lists(sub: str, rest: list[str]) -> bool:
    """Whether ``git branch``/``git tag`` with the words ``rest`` lists (see
    :func:`_git_query`)."""
    listing = sub == "tag" and not rest
    short = "arvil" if sub == "branch" else "li"
    operands = 0
    i = 0
    while i < len(rest):
        w = rest[i]
        i += 1
        name, eq, _value = w.partition("=")
        nxt = rest[i] if i < len(rest) else ""
        if w == "--":
            operands += len(rest) - i
            break
        if name in _GIT_LIST_VALUED:
            listing = listing or name == "--points-at"
            i += 0 if eq else 1
        elif name in _GIT_LIST_FILTERS:
            listing = True
            i += 1 if not eq and nxt and not nxt.startswith("-") else 0
        elif name in _GIT_LIST_FLAGS or (sub == "branch" and name in _GIT_BRANCH_FLAGS):
            listing = listing or name == "--list"
        elif sub == "tag" and re.fullmatch(r"-n\d*", w):
            listing = True
        elif w.startswith("-") and not w.startswith("--") and len(w) > 1 and \
                set(w[1:]) <= set(short):
            listing = listing or "l" in w
        elif w.startswith("-"):
            return False
        else:
            operands += 1
    return listing or not operands


def _git_config_reads(rest: list[str], at: str, root: str | None) -> bool:
    """Whether ``git config`` with the words ``rest`` only reads (see
    :func:`_git_query`)."""
    reads = False
    operands: list[str] = []
    i = 0
    while i < len(rest):
        w = rest[i]
        i += 1
        if w in _GIT_CONFIG_READS:
            reads = True
        elif w in ("--file", "-f") or w.startswith("--file="):
            value = w.partition("=")[2] if "=" in w else (rest[i] if i < len(rest) else "")
            i += 0 if "=" in w else 1
            if _place_in_workspace(at, value, root) is None:
                return False
        elif w.startswith("-") and w not in _GIT_CONFIG_SHAPES:
            return False
        elif not w.startswith("-"):
            operands.append(w)
    # `git config NAME` gets a value, as `git config get NAME` and `git
    # config list` do in git 2.46; `git config NAME VALUE` sets one.
    return reads or (len(operands) == 1 and operands[0] != "list") or (
        bool(operands) and operands[0] in ("get", "list") and len(operands) <= 2)


def _find_reads_only(argv: list[str], at: str, root: str | None) -> bool:
    """Whether ``find`` (unwrapped) only reads what it finds inside the
    workspace: literal start points there, no ``-L``/``-follow`` or names
    from a file, and its only actions ``-exec``/``-execdir`` of a program
    that prints counts, sums, names or metadata
    (:data:`_FIND_EXEC_COUNTERS`, ``gofmt -l``) or what the files hold
    (:data:`_FIND_EXEC_PRINTERS`), given only options and ``{}`` (and the
    pattern or filter), and what it may hand that program holds no secret
    (:func:`_find_meets_no_secret`). ``-delete``, ``-ok``, ``-fprint`` and
    the rest write or ask, and any other program may write."""
    roots: list[str] = []
    i = 1
    while i < len(argv) and argv[i] in ("-H", "-P"):
        i += 1
    while i < len(argv) and not argv[i].startswith("-") and argv[i] not in ("(", "!"):
        roots.append(argv[i])
        i += 1
    starts = [_place_in_workspace(at, r, root) for r in roots or ["."]]
    if any(start is None for start in starts):
        return False
    if any(a in ("-L", "-follow", "-D") or a.startswith(("-files0-from", "-O"))
           for a in argv):
        return False
    j = 0
    while j < len(argv):
        a = argv[j]
        j += 1
        if a not in _FIND_ACTIONS:
            continue
        if a not in ("-exec", "-execdir"):
            return False
        cmd: list[str] = []
        while j < len(argv) and argv[j] != ";" and not (argv[j] == "+" and cmd and cmd[-1] == "{}"):
            cmd.append(argv[j])
            j += 1
        j += 1
        if not cmd or not _find_exec_reads(cmd):
            return False
    return _find_meets_no_secret(argv[i:], [s for s in starts if s], root)


#: How many entries the hook walks to see what a ``find`` may hand on.
_FIND_WALK_MAX = 5000


def _find_name_may_match(name: str, pattern: str, fold: bool) -> bool:
    """Whether find's ``-name`` pattern (``-iname`` when ``fold``) may
    match the base name ``name``. Only ``*`` and ``?`` are read: a pattern
    with a bracket or a backslash is taken to match every name, so the
    walk in :func:`_find_meets_no_secret` never passes over what find
    hands on (``-name '\\.env*'`` matches ``.env``)."""
    if "[" in pattern or "\\" in pattern:
        return True
    expr = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.fullmatch(expr, name, re.DOTALL | (re.IGNORECASE if fold else 0)) is not None


def _find_meets_no_secret(expr: list[str], starts: list[str], root: str | None) -> bool:
    """Whether ``find`` with the expression ``expr``, from the physical
    start points ``starts`` in the workspace, can hand its ``-exec``
    program no secret, no link out of the workspace or to a secret, and
    nothing but files and directories. The hook walks the start points as
    find does (no link followed, ``-maxdepth`` kept), at most
    :data:`_FIND_WALK_MAX` entries: past that it cannot tell. When the
    expression joins its tests only by and, an entry that a ``-name`` or
    ``-iname`` pattern not negated does not match is passed over (``find
    src -name '*.py'`` never hands on ``src/.env``;
    :func:`_find_name_may_match`)."""
    top = _real_root(root) if root else None
    if not top:
        return False
    plain = not any(t in ("-o", "-or", "(", ")", ",") for t in expr)
    pats = [(expr[k + 1], t == "-iname") for k, t in enumerate(expr[:-1])
            if plain and t in ("-name", "-iname") and expr[k - 1:k] not in (["!"], ["-not"])]
    depth_max: float = math.inf
    for k, t in enumerate(expr[:-1]):
        if t == "-maxdepth":
            if not expr[k + 1].isdigit():
                return False
            depth_max = min(depth_max, int(expr[k + 1]))

    def handed_on(name: str) -> bool:
        return all(_find_name_may_match(name, pat, ci) for pat, ci in pats)

    def secret(path: str) -> bool:
        return bool(_SECRET_PATH_RE.search(_scoped_to(path, top))
                    or _SECRET_BARE_RE.match(os.path.basename(path)))

    seen = 0
    todo = [(start, 0) for start in starts]
    while todo:
        folder, depth = todo.pop()
        if depth >= depth_max:
            continue
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue  # find cannot read it either
        for entry in entries:
            seen += 1
            if seen > _FIND_WALK_MAX:
                return False
            try:
                link = entry.is_symlink()
                folder_here = not link and entry.is_dir(follow_symlinks=False)
                regular = not link and entry.is_file(follow_symlinks=False)
            except OSError:
                return False
            if handed_on(entry.name):
                if link:
                    if _read_path_class(entry.path, root) is not None:
                        return False
                elif not (folder_here or regular) or secret(entry.path):
                    return False
            if folder_here:
                todo.append((entry.path, depth + 1))
    return True


def _find_exec_reads(cmd: list[str]) -> bool:
    """Whether one ``find -exec`` command only reads (see
    :func:`_find_reads_only`)."""
    prog, args = cmd[0], cmd[1:]
    banned = _FIND_EXEC_BANNED.get(prog, ())
    first_operand = prog in ("grep", "egrep", "fgrep", "jq")
    valued = _READER_VALUE_OPTS.get(prog, "") if prog in _FIND_EXEC_PRINTERS else ""
    operands: list[str] = []
    given = False  # the pattern given by -e or --regexp
    i = 0
    while i < len(args):
        w = args[i]
        i += 1
        if w == "{}":
            continue
        if w.startswith("--"):
            if w.partition("=")[0] in banned:
                return False
            given = given or (prog != "jq" and w.startswith("--regexp"))
            continue
        if not w.startswith("-") or w == "-":
            operands.append(w)
            continue
        letters = w[1:]
        if w in banned or any("-" + c in banned for c in letters):
            return False
        # A value option ending the cluster takes the next word (`head -n 5`).
        if letters[-1] in valued:
            given = given or (prog != "jq" and letters[-1] == "e")
            i += 1
    if prog == "gofmt":
        return not operands and "-l" in args and all(
            w in ("-l", "-s", "-e") for w in args if w.startswith("-"))
    if first_operand and operands and not given:
        operands = operands[1:]  # the pattern or the filter
    return not operands and (prog in _FIND_EXEC_COUNTERS or prog in _FIND_EXEC_PRINTERS)


def _ctx_would_run(got: dict[str, Any], script: bool) -> bool:
    """Whether ``got``, the decision for a command alone, is ctx's own
    answer about its output only: a capture (ctx would run it under ``ctx
    run``, asked or refused with that rewrite), or, for a ``script`` (a
    program named by its path in the workspace: ``./scripts/test.sh``), a
    question only about its output bound, which ``ctx run`` or a
    redirection into a file answers. A program named bare that is asked
    about alone (``rm -rf build``, ``cp a b``) is not. Never one with a
    safety rule or a Read-rule ask in it."""
    if got.get("_safety") or got.get("_read_rule") or _is_safety_ask(got):
        return False
    if got.get("decision") in ("deny", "force_ask") and isinstance(got.get("_rewrite"), dict):
        return True
    return (script and got.get("decision") == "force_ask" and not got.get("_rewrite")
            and "unknown output bound" in str(got.get("reason") or ""))


def _workspace_script(words: list[str], at: str, root: str | None) -> bool:
    """Whether ``words`` (a command's words, redirections out) run a
    program named by a path to a file in the workspace (``./s.sh``,
    ``scripts/check.sh``), or a shell given such a file as its first word
    and no option (``bash scripts/check.sh``; the file must exist, since a
    shell looks a name it cannot open up on ``PATH``), behind no wrapper
    that moves or elevates it."""
    argv, elevated, moved = _unwrap_for_read(words)
    if not argv or elevated or moved:
        return False
    if "/" in argv[0]:
        return _place_in_workspace(at, argv[0], root) is not None
    if os.path.basename(argv[0]) not in _SHELLS or len(argv) < 2 or argv[1][:1] in ("-", "+"):
        return False
    script = _place_in_workspace(at, argv[1], root)
    return script is not None and os.path.isfile(script)


def _ctx_quiet(argv: list[str], policy: dict[str, Any], _depth: int,
               cwd: str | None, here: dict[str, Any], before: str | None) -> bool:
    """Whether ``argv`` (``ctx ...``, unwrapped) is one of ctx's own
    commands that needs no question when it is joined to a captured part:
    ``view``, ``map``, ``job`` without :data:`_CTX_JOB_ACTING`, and ``ctx
    run [options] -- X`` run in the workspace where X alone would be
    captured, a workspace script asked about only for its output bound
    (:func:`_ctx_would_run`), vouched for, or is itself such a part. ctx
    bounds what ``ctx run`` prints. A ``ctx run`` of anything else (``ctx
    run -- git push``, ``ctx run -- rm -rf build``) runs a command the
    agent would need approval for, so it still counts. ``before`` is the
    line up to this part, which may change the root markers ctx finds for
    ``--cwd`` (:func:`_ctx_run_dir`); None when that is not known."""
    if len(argv) < 2 or not _is_ctx_invocation(shlex.join(argv), cwd):
        return False
    if argv[1] in _CTX_QUIET_VERBS:
        for w in argv[2:] if argv[1] == "job" else ():
            name = w[2:].partition("=")[0] if w.startswith("--") else ""
            if name and any(full.startswith(name) for full in _CTX_JOB_ACTING):
                return False
        return True
    run = _ctx_run_split(argv)
    if run is None or _depth > 2:
        return False
    rargv, workspace = run
    sep = _ctx_run_command_at(rargv)
    at = here.get("cwd") or cwd
    if sep is None or sep >= len(rargv) or not at:
        return False
    marks = before is None or _mentions_root_marker(argv[0] + " " + " ".join(argv[1:])) \
        or _may_change_markers(before)
    where = _ctx_run_dir(rargv, workspace, at, marks, here)
    if where is None or not _in_workspace(where, policy.get("_ws_root")):
        return False
    shell = any(_long_option(w, _CTX_RUN_FLAGS)[0] == "shell" for w in rargv[2:sep])
    inner = rargv[sep:]
    text = inner[0] if shell and len(inner) == 1 else shlex.join(inner)
    there = {**here, "cwd": where, "cwd_log": where}
    there["key"] = _ctx_key(there)
    got = classify_command(text, policy, _depth + 1, cwd=cwd, part=True, shctx=there)
    if _ctx_would_run(got, not shell and _workspace_script(inner, where, policy.get("_ws_root"))):
        return True
    if got.get("decision") != "allow" or shell:
        return False
    part = _part_program(text)
    return part is not None and bool(part[0]) and (
        _vouched(*part) or _needs_no_question(text, policy, _depth + 1, cwd, there, None))


def _may_change_markers(before: str) -> bool:
    """Whether the line ``before`` a part may make, move or remove a root
    marker ctx's root walk reads (``ctx.toml``, ``.git``): it names one,
    holds a redirection that writes or a substitution, does not split, or
    runs anything but ``cd``, a test or ``echo``."""
    from ctx.shsplit import split_spans

    if not before.strip(_SH_BLANKS):
        return False
    if _mentions_root_marker(before) or any(c in before for c in (">", "$(", "`", "<(")):
        return True
    spans = split_spans(before)
    return spans is None or any(_command_word(before[a:b]) not in _NO_WRITE_PROGS
                                for _seg, a, b in spans)


def _needs_no_question(seg: str, policy: dict[str, Any], _depth: int, cwd: str | None,
                       here: dict[str, Any], before: str | None) -> bool:
    """Whether the part ``seg``, which capture does not take in (as in
    1.9.0), still needs no question when it is joined to a part whose
    output ctx would capture (the unvouched-part rule in
    :func:`_compound_verdict_parts`). The line then runs as typed, or is
    captured, as 1.9.0 decided it. The part must run in a directory the
    hook places in the workspace, with no wrapper that moves or elevates
    it, and send its output only where :func:`_quiet_output` allows; and
    it must be a git query (:func:`_git_query`), one of ctx's own reads or
    a ``ctx run`` of one (:func:`_ctx_quiet`), a ``find`` that only reads
    (:func:`_find_reads_only`), or a part whose output redirection alone
    kept it from what ctx gives it bare (``npm test > test.log 2>&1``:
    ``npm test`` alone is captured, so ctx would run it anyway;
    ``./scripts/test.sh > t.log 2>&1``: a workspace script asked about
    alone only for its output bound, which the redirection answers; not
    ``rm -rf build > x.log``). ``before`` is the line up to the part
    (:func:`_ctx_quiet`)."""
    words = _shell_words(seg)
    at = here.get("cwd") or cwd
    root = policy.get("_ws_root")
    if words is None or not at or here.get("cwd_lost") or here.get("dir_gone") or \
            not _in_workspace(_physical_path(None, at), root):
        return False
    redirected = _quiet_output(words, at, root)
    if redirected is None:
        return False
    bare = _split_redirects(words)[0]
    argv, elevated, moved = _unwrap_for_read(bare)
    if not argv or elevated or moved:
        return False
    prog = os.path.basename(argv[0])
    if prog == "git" and _git_query(argv, at, root):
        return True
    if prog == "ctx" and _ctx_quiet(argv, policy, _depth, cwd, here, before):
        return True
    if prog == "find" and _find_reads_only(argv, at, root):
        return True
    if not redirected or "$" in seg or "`" in seg:
        return False
    return _ctx_would_run(classify_command(shlex.join(bare), policy, _depth + 1, cwd=cwd,
                                           part=True, shctx=here),
                          _workspace_script(bare, at, root))


#: A word that is an http(s) address, not a file.
_WEB_ADDRESS_RE = re.compile(r"https?://[^\s'\"]*\Z")
#: What sets a name off inside a word: ``=``, ``:``, ``@``, quotes, brackets.
_NAME_BREAK_RE = re.compile(r"[^\w./~+-]+")


def _expands(text: str) -> bool:
    """Whether the shell text ``text`` holds a backquote, or a ``$`` that
    expands to something other than a special parameter (``$?``, ``$#``,
    ``$$``, ``$!``, ``$-``), outside single quotes. A ``$`` before anything
    that cannot start an expansion (``grep -v "^$"``) is a plain ``$``; a
    ``$'...'`` or ``$"..."`` quote counts as one."""
    i, quote = 0, ""
    while i < len(text):
        c = text[i]
        if quote == "'":
            quote = "" if c == "'" else quote
        elif c == "\\":
            i += 1
        elif c == "'" and not quote:
            quote = "'"
        elif c == '"':
            quote = "" if quote else '"'
        elif c == "`":
            return True
        elif c == "$":
            nxt = text[i + 1:i + 2]
            special = nxt in ("?", "#", "$", "!", "-") or (
                nxt == "{" and text[i + 2:i + 3] in ("?", "#", "$", "!", "-")
                and text[i + 3:i + 4] == "}")
            if not special and nxt and (nxt.isalnum() or nxt in "_{(@*'" or (
                    nxt == '"' and not quote)):
                return True
        i += 1
    return False


def _names_stay_in_workspace(seg: str, at: str | None, root: str | None) -> bool:
    """Whether every name the part ``seg`` spells, run in ``at``, is a place
    in the workspace that is not a secret. Each word is cut where a name in
    code or in an option's value is set off (``--from-file=.env``,
    ``HEAD:.env``, ``@../f``, ``open('../f')``), and each piece is resolved
    as a path from ``at``. A word with an expansion other than a special
    parameter (``$?``) or a backquote does not pass (:func:`_expands`);
    ``/dev/null`` and an http(s) address do. The hook does not read what a
    program like ``python3 -c`` does with a name, so this looks at every
    name."""
    words = _shell_words(seg)
    if words is None or not at or not root or _expands(seg):
        return False
    for word in words:
        if word == "/dev/null" or _WEB_ADDRESS_RE.match(word):
            continue
        for name in _NAME_BREAK_RE.split(word):
            if name and _read_path_class(os.path.join(at, name), root) is not None:
                return False
    return True


def _plain_base64_part(segment: str) -> bool:
    """``base64`` as a compound part is vouched like the other text readers
    in ``_INERT_PARTS`` -- but only the real tool reading: a bare program
    name, no environment prefix, no output file."""
    try:
        words = shlex.split(segment)
    except ValueError:
        return False
    argv = _unwrap(words)
    if not argv or argv[0] != "base64":
        return False
    prefix = words[: len(words) - len(argv)]
    if any(_ENV_ASSIGN_RE.match(t) or os.path.basename(t) == "env" for t in prefix):
        return False
    return not _text_reader_writes("base64", argv)


def _part_program(segment: str) -> tuple[str, list[str]] | None:
    """The program a part runs and its words, unwrapped, with its
    redirections taken off where the shell takes them (``2>/dev/null
    mkdir -p out`` runs mkdir); None when the part does not split."""
    try:
        argv = _unwrap(shlex.split(segment))
    except ValueError:
        return None
    argv = _program_words(segment, argv)
    if not argv:
        return "", []
    return os.path.basename(argv[0]), argv


def _program_words(text: str, argv: list[str]) -> list[str]:
    """``argv`` (``text`` split and unwrapped), or, when ``text`` holds a
    redirection the shell reads, its words with every redirection and its
    target taken off, wherever it stands, and unwrapped: ``2>/dev/null
    bash -o pipefail -c …`` runs bash, as the Read rule reads it."""
    words = _shell_words(text)
    if words is None or not any(isinstance(w, _Redirect) for w in words):
        return argv
    return _unwrap(_split_redirects(words)[0])


def _plain_part_decision(seg: str, d: dict[str, Any], part: tuple[str, list[str]] | None,
                         policy: dict[str, Any], _depth: int, cwd: str | None,
                         shctx: dict[str, Any] | None) -> dict[str, Any] | None:
    """The decision for a part ctx does not vouch for, taken without its
    redirections, when they alone made it a capture: ``mkdir -p out
    2>/dev/null`` is captured for its ``>``, while ``mkdir -p out`` is
    left for the host to judge (allowed as typed). None otherwise: ctx
    vouches for the part, or the part without them is not allowed either
    (``rm -f x 2>/dev/null`` stays captured, as in 1.9.0)."""
    if (part is None or not part[0] or d.get("decision") == "allow"
            or not isinstance(d.get("_rewrite"), dict) or d.get("_safety")):
        return None
    words = _shell_words(seg)
    if words is None or not any(isinstance(w, _Redirect) for w in words):
        return None
    if _vouched(*part):
        return None
    plain = classify_command(shlex.join(_split_redirects(words)[0]), policy, _depth + 1,
                             cwd=cwd, part=True, shctx=shctx)
    if plain.get("decision") != "allow" or plain.get("_rewrite"):
        return None
    return plain


def _silent_part(prog: str, argv: list[str], d: dict[str, Any]) -> bool:
    """Whether a part that sets the shell's state, asked about alone only
    for its output bound, prints nothing: ``:``, ``set`` with options or
    operands (``set -euo pipefail``, not a bare ``set`` or ``set -o``),
    ``export``, ``readonly``, ``declare``, ``typeset`` and ``local`` with
    names and no ``-p``, ``-f`` or ``-F``, ``unset`` with names,
    ``unalias`` with names or ``-a``, ``shopt -s``/``-u``/``-q`` with
    names, and ``alias NAME=VALUE``."""
    if (prog not in _INERT_PARTS or d.get("decision") != "force_ask" or d.get("_rewrite")
            or "unknown output bound" not in str(d.get("reason") or "")):
        return False
    args = argv[1:]
    opts = [a for a in args if a[:1] in ("-", "+") and len(a) > 1 and a != "--"]
    names = [a for a in args if a not in opts and a != "--"]
    letters = "".join(a[1:] for a in opts)
    if prog == ":":
        return True
    if prog == "set":
        # `-o`/`+o` with no name after it lists the options.
        tail = args[-1] if args else ""
        return bool(args) and not (tail[:1] in ("-", "+") and tail.endswith("o"))
    if prog in ("export", "readonly", "declare", "typeset", "local"):
        return bool(names) and not set(letters) & set("pfF")
    if prog == "unset":
        return bool(names)
    if prog == "unalias":
        return bool(names) or "a" in letters
    if prog == "shopt":
        return bool(names) and bool(set(letters) & set("suq")) and "p" not in letters
    if prog == "alias":
        return bool(names) and all("=" in a for a in names)
    return False


#: bash's ``time`` with ``-p`` or ``--``, where a command may start: at the
#: start of the text, after an operator, ``!``, a bracket or a backquote,
#: or after a keyword that starts a command (``if``, ``then``, ``do`` ...).
#: 1.9.0 took the option for the program (:func:`_unread_wrapper`).
_TIME_OPTION_RE = _LazyRe(
    r"(?:^|[;&|(){}!`\n]|(?<![\w./-])(?:if|then|else|elif|do|while|until))[ \t]*"
    r"time(?:[ \t]+(?:-p|--))+(?=[ \t\n;&|()]|$)")
#: A function definition (``f() {``, ``function f {``), searched in a line
#: with its quoted text blanked.
_FUNCTION_DEF_RE = _LazyRe(
    r"(?:^|[;&|(){}\s])(?:function[ \t]+[A-Za-z_][\w-]*|[A-Za-z_][\w-]*[ \t]*\([ \t]*\))")
#: A here-document operator (not a here-string's), in the same text.
_HEREDOC_OP_RE = _LazyRe(r"(?<!<)<<(?!<)")
#: Programs that read the files they are given and print only a count, a
#: digest, a file type or where two files differ. The hook lets them run
#: wherever the files lie (`wc -l ../f`), as 1.9.0 did, except on a line
#: with a wrapper 1.9.0 did not read (:func:`_wrapped_unjudged`).
_COUNTERS = frozenset({"wc", "md5sum", "sha1sum", "sha224sum", "sha256sum", "sha384sum",
                       "sha512sum", "b2sum", "cksum", "sum", "cmp", "file"})


def _unwrap_as_190(argv: list[str]) -> list[str]:
    """``argv`` past the wrappers 1.9.0 took off (its ``unwrap_argv``):
    ``sudo``, ``doas``, ``time`` and ``command`` without their options,
    ``env`` with its options but not their values (``env -C sub cat`` ran
    ``sub``), and ``nice``, ``nohup``, ``stdbuf``, ``timeout``, ``xvfb-run``
    and ``bwrap`` with theirs."""
    i = 0
    while i < len(argv):
        prog = os.path.basename(argv[i])
        if _ENV_ASSIGN_RE.match(argv[i]):
            i += 1
            continue
        if prog not in _WRAPPERS:
            break
        i += 1
        if prog == "bwrap":
            if "--" in argv[i:]:
                i = argv.index("--", i) + 1
                continue
            while i < len(argv) and argv[i].startswith("-"):
                i += (3 if argv[i] in _BWRAP_TWO_ARG_FLAGS
                      else 2 if argv[i] in _BWRAP_ONE_ARG_FLAGS else 1)
        elif prog == "timeout":
            while i < len(argv) and argv[i].startswith("-"):
                i += 2 if argv[i] in ("-k", "-s", "--signal", "--kill-after") else 1
            i += 1 if i < len(argv) else 0
        elif prog in ("stdbuf", "nice", "nohup", "xvfb-run"):
            while i < len(argv) and argv[i].startswith("-"):
                i += 2 if argv[i] in ("-n", "--adjustment", "-s", "-a") else 1
        elif prog == "env":
            while i < len(argv) and (argv[i].startswith("-") or _ENV_ASSIGN_RE.match(argv[i])):
                i += 1
    return argv[i:]


def _unread_wrapper(stripped: str, spans: list[tuple[str, int, int]]) -> bool:
    """Whether a command of the line ``stripped`` (its parts are ``spans``)
    stands behind a wrapper 1.9.0 did not read, so that 1.9.0 asked about
    the line, taking the wrapper's option for an unknown program: ``time
    -p`` or ``time --`` wherever a command may start (``time -p ! cat``,
    ``time -p { cat; }``, ``time -p if ...``, ``ls; time -p cat``, joined
    over a backslash-newline), ``sudo`` or ``doas`` with an option (``sudo
    -n``, ``sudo -u root``), ``env -C DIR``, ``command -p``, and any other
    wrapper this hook takes off and 1.9.0 did not
    (:func:`_unwrap_as_190`). Quoted text and the bodies of here-documents
    no shell runs are not searched."""
    bare = stripped.replace("\\", "").replace("'", "").replace('"', "")
    if not any(name in bare for name in _WRAPPERS):
        return False
    from ctx.shsplit import blank_quoted

    text = _data_bodies_blanked(stripped)
    plain = blank_quoted(text)
    if _TIME_OPTION_RE.search((text if plain is None else plain).replace("\\\n", "")):
        return True
    for _seg, start, end in spans:
        words = _shell_words(stripped[start:end])
        if words is None:
            continue
        argv = _split_redirects(words)[0]
        if _unwrap_as_190(argv) != _unwrap(argv):
            return True
    return False


def _wrapped_unjudged(text: str, ctx: dict[str, Any] | None, policy: dict[str, Any],
                      cwd: str | None) -> bool:
    """Whether the part ``text`` (as written, its substitutions in it)
    hands a program that reads files one the hook does not judge: a name
    made by a command substitution (``cat $(echo f)``, ``wc -l $(echo
    f)``, ``file `echo f```), or, to one of :data:`_COUNTERS`, a path
    outside the workspace or one the hook cannot place (``wc -l ../f``).
    The hook lets these run, as 1.9.0 did, except on a line with a wrapper
    1.9.0 did not read, where 1.9.0 asked (:func:`_unread_wrapper`). A
    substitution given to a program that reads no file by it (``make -j
    $(nproc)``, ``git log $(git rev-parse HEAD)``) is not counted."""
    if _runtime_read(text, ctx or {}):
        return True
    words = _shell_words(text)
    if words is None:
        return False
    argv = _split_redirects(words)[0]
    inner = _unwrap_for_read(argv)[0]
    ops = [w for w in inner[1:] if not w.startswith("-")]
    if not ops or os.path.basename(inner[0]) not in _COUNTERS:
        return False
    if any(("$(" in w or "`" in w) and _expand_word(w, ctx) is None for w in ops):
        return True
    # Judged as the files `cat` would read there: the wrappers in front
    # (`env -C DIR`) move it as they move the counter.
    lead = (argv[i] for i in range(len(argv) - len(inner)))
    probe = shlex.join([*lead, "cat", "--", *ops])
    return _read_rule_verdict(probe, policy, cwd, ctx) in ("outside", "lost", "secret")


def _wrapped_feeds(stripped: str) -> bool:
    """Whether the line ``stripped`` defines a function and holds a
    here-document (``f() { bash; }; f <<EOF``): the hook does not follow
    a function's call to what its body does with the body of the
    here-document, and a line with a wrapper 1.9.0 did not read keeps the
    question 1.9.0 asked (:func:`_unread_wrapper`). Quoted text and the
    bodies of here-documents no shell runs (a Python file written with
    ``cat > f.py <<'EOF'``) are not searched."""
    from ctx.shsplit import blank_quoted

    text = _data_bodies_blanked(stripped)
    plain = blank_quoted(text)
    text = text if plain is None else plain
    return bool(_HEREDOC_OP_RE.search(text) and _FUNCTION_DEF_RE.search(text))


def _wrapped_line_ask(command: str, d: dict[str, Any], policy: dict[str, Any],
                      cwd: str | None, shctx: dict[str, Any] | None) -> dict[str, Any] | None:
    """For a line of one part (:func:`classify_command`) whose answer ``d``
    lets it run (an allow or a capture): the question 1.9.0 asked, when
    the line has a wrapper 1.9.0 did not read (:func:`_unread_wrapper`)
    and reads what the hook does not judge (:func:`_wrapped_unjudged`,
    :func:`_wrapped_feeds`): ``time -p wc -l ../f``, ``sudo -n wc -l
    $(echo f)``, ``time -p f() { bash; }; f <<EOF``. A compound line is
    judged part by part (_compound_verdict_parts). None otherwise."""
    reason = str(d.get("reason") or "")
    if d.get("_user_allow") or d.get("_safety") or _is_safety_ask(d) or not (
            d.get("decision") == "allow" or d.get("_rewrite") or (
                d.get("decision") == "deny" and (
                    "unknown output bound" in reason or "ctx run" in reason))):
        return None
    from ctx.shsplit import split_spans

    stripped = command.strip(_SH_BLANKS)
    body: list[bool] = []
    spans = split_spans(stripped, body) if _SHELL_META_RE.search(stripped) else None
    if spans is None:
        spans, body = [(stripped, 0, len(stripped))], [False]
    main = [span for span, in_body in zip(spans, body) if not in_body]
    if not main or not _unread_wrapper(stripped, spans) or not (
            _wrapped_feeds(stripped) or any(
                _wrapped_unjudged(stripped[start:end], shctx, policy, cwd)
                for _seg, start, end in main)):
        return None
    from ctx.textutil import clip_redacting

    quoted = clip_redacting(main[0][0].splitlines()[0], 80, _redaction_policy(policy))
    return _force_ask(
        "CTX_CONTEXT_GUARD: part of this command is something ctx cannot "
        f"vouch for ({quoted!r}), so the whole is put to you as written. To "
        f"run all of it with bounded output: ctx run --shell -- {shlex.quote(stripped)}")


def _script_names_secret(seg: str, cwd: str | None) -> bool:
    """Whether ``seg``, a command in a here-document's body that a shell
    reads as its script, has a program word that names a secret-bearing
    file. The command's other words get the secret check as any part's
    do. The program word needs this one: the hook may judge as a script a
    body that the shell's own script reads as data (``bash -c 'cat
    $(cat)' <<EOF`` with ``.env`` in the body opens .env)."""
    part = _part_program(seg)
    if part is None or not part[1]:
        return False
    return _names_secret_path(["", part[1][0]], cwd)


def _runtime_read(text: str, ctx: dict[str, Any]) -> bool:
    """Whether the part ``text`` (as written, its substitutions in it)
    hands a reader a file named by a command substitution, which the Read
    rule leaves unjudged (``cat $(echo f)``, or the same in backquotes). A
    name in a variable (``cat "$X"``, also one a substitution set) or a
    file redirected in is not counted: 1.9.0 captured those behind any
    wrapper."""
    words = _shell_words(text)
    if words is None:
        return False
    argv = _unwrap_for_read(_split_redirects(words)[0])[0]
    prog = os.path.basename(argv[0]) if argv else ""
    if prog not in _FILE_READERS:
        return False
    return any(("$(" in op or "`" in op) and _expand_word(op, ctx) is None
               for op in _reader_operands(prog, argv))


def _opaque_script_ask(stripped: str, sh_argv: list[str]) -> dict[str, Any] | None:
    """The ask for a shell (``sh_argv``, unwrapped and without its
    redirections) that runs a command string ctx cannot judge, or None. Its
    script is judged by the Read rule only where ctx can find it among the
    shell's options and split it (``bash -ec``, ``bash -r -c``, ``ksh -c``,
    ``$SHELL -c``). Behind options ctx does not read (``bash -o pipefail
    -c``), or when it does not split (``bash -ec 'case x in x) cat ../f;;
    esac'``), a capture would run it unread: it is put to the user as
    written, as ``bash -c`` with such a script is. Marked ``_opaque_script`` so that a
    here-document body's substitution and a lone part of a loop or group
    that holds one count it too."""
    if not (sh_argv and _shell_word(sh_argv[0]) and _shell_runs_string(sh_argv)):
        return None
    from ctx.shsplit import split_spans

    script = _shell_script(sh_argv)
    if script is None:
        out = _force_ask(
            "CTX_CONTEXT_GUARD: this shell runs a script behind shell options ctx "
            "does not read, so ctx has not judged the script and puts it to you as "
            "written. To have it judged, put the options inside the script "
            "(bash -c 'set -o pipefail; ...'). To run it with bounded output: "
            f"ctx run --shell -- {shlex.quote(stripped)}")
    elif split_spans(script.strip(_SH_BLANKS)) is None:
        out = _unsplit_force_ask(shlex.quote(stripped))
    else:
        return None
    out["_opaque_script"] = "1"
    return out


def _shell_word(word: str) -> bool:
    """Whether ``word``, a program word with its quotes taken out, names a
    shell: by its name (``bash``, ``/bin/sh``) or as a variable that holds
    one (``$SHELL``, ``${SHELL:-/bin/sh}``, ``$BASH``, ``$0``)."""
    from ctx.shsplit import shell_variable

    return os.path.basename(word) in _SHELLS or shell_variable(word)


class _RedactionPolicy:
    """The [redaction] section as ``clip_redacting`` reads it (``enabled``,
    ``patterns``), built from the guard's policy dict."""

    __slots__ = ("enabled", "patterns")

    def __init__(self, enabled: bool, patterns) -> None:
        self.enabled, self.patterns = enabled, patterns


def _redaction_policy(policy: dict[str, Any]):
    """None (every pattern) unless ctx.toml narrows or disables redaction."""
    if "redaction_enabled" not in policy and "redaction_patterns" not in policy:
        return None
    from ctx.textutil import REDACTION_PATTERNS

    pats = policy.get("redaction_patterns")
    return _RedactionPolicy(bool(policy.get("redaction_enabled", True)),
                            tuple(pats) if isinstance(pats, list) else tuple(REDACTION_PATTERNS))


#: How the Read rule's lost-directory reason starts (_LOST_DIR_READ_REASON).
_LOST_READ_HEAD = "CTX_CONTEXT_GUARD: ctx cannot tell whether this path"
_READ_ASK_RANK = {"CTX_CONTEXT_GUARD: path is not a regular file": 3,
                  "CTX_CONTEXT_GUARD: path resolves outside": 2,
                  _LOST_READ_HEAD: 1}


def _compound_verdict(
    stripped: str, policy: dict[str, Any], _depth: int, *, cwd: str | None,
    shctx: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The compound verdict with the Read rule judged over EVERY part.

    A part's Read-rule ask (outside, not a file) does not end the walk the
    way a safety answer does: the parts are classified on their base
    decisions, so a later part's secret ask, committed deny or in-place ask
    is still found, and the whole command's base decision is what a user
    allow rule may restore (_host_allow_keeps_base). A secret is never a
    Read-rule ask here: it returns as the safety answer it is."""
    read_asks: list[dict[str, Any]] = []
    result = _compound_verdict_parts(stripped, policy, _depth, cwd=cwd, shctx=shctx,
                                     read_asks=read_asks)
    return _merge_read_asks(result, read_asks)


def _merge_read_asks(result: dict[str, Any] | None, read_asks: list[dict[str, Any]],
                     ) -> dict[str, Any] | None:
    """``result``, the base decision of a line, with the strongest of its
    parts' Read-rule asks laid over it (the base kept for a host allow rule
    to restore), unless ``result`` is a safety answer or an in-place ask."""
    if result is None or not read_asks:
        return result
    if (result.get("_safety") or _is_safety_ask(result)
            or "CTX_CONTEXT_GUARD: in-place" in str(result.get("reason") or "")):
        return result
    strongest = max(read_asks, key=lambda d: max(
        (r for k, r in _READ_ASK_RANK.items() if str(d.get("reason", "")).startswith(k)),
        default=0))
    out = {k: v for k, v in strongest.items() if k != "_base"}
    out["_base"] = result
    if str(out.get("reason") or "").startswith(_OUTSIDE_READ_REASONS):
        out["_read_rule"] = "1"
    return out


def _here_string_read_ask(stripped: str, policy: dict[str, Any], _depth: int,
                          cwd: str | None, shctx: dict[str, Any] | None
                          ) -> dict[str, Any] | None:
    """The Read rule's ask for a line ctx cannot split only because it holds
    a here-string, judged on the line with the here-strings taken out (each
    is data on a command's input): ``<<< x . ./s.sh; head -n 3 outside.txt``
    still sources s.sh before the read, and ``<<< x cat ../f`` still reads
    ../f. A literal here-string a shell reads as its script is judged as
    that script (``bash <<< 'cat ../f'``). None when that line says nothing
    the Read rule asks about, or does not split either."""
    from ctx.shsplit import here_strings_as_documents, split_spans

    if "<<<" not in stripped:
        return None
    rest = here_strings_as_documents(stripped)
    if rest is None or not rest.strip(_SH_BLANKS) or split_spans(rest) is None:
        return None
    got: dict[str, Any] = dict(classify_command(rest, policy, _depth + 1, cwd=cwd,
                                                shctx=shctx))
    reason = str(got.get("reason") or "")
    if not reason.startswith(_READ_REASON_HEADS):
        return None
    if reason.startswith(_LOST_READ_HEAD) and _here_scripts_read_nothing(
            stripped, policy, _depth, cwd, shctx):
        return None
    if "_base" in got:
        # What a host allow rule may restore is the ask for the whole line.
        got["_base"] = _unsplit_force_ask(shlex.quote(stripped))
    return got


def _here_scripts_read_nothing(stripped: str, policy: dict[str, Any], _depth: int,
                               cwd: str | None, shctx: dict[str, Any] | None) -> bool:
    """Whether the line ``stripped``, which only its here-strings keep
    unsplit, reads nothing the Read rule asks about when each literal
    here-string a shell reads is judged as that shell's ``-c`` script: it
    starts where the shell runs, after the line's own flat list (``cd sub
    && bash <<< 'cat a.txt'`` reads sub/a.txt), and follows its own (``sh
    <<< 'cd ..; cat f'`` reads ../f). The rest of the line is judged with
    the here-strings blanked. Taken as a here-document, the script makes
    the line one the hook does not follow a ``cd`` through, so its reads
    would be asked about as a lost directory. False when a script is not
    found that way (``bash /dev/fd/3 3<<< ...``), does not split, or reads
    something the rule asks about."""
    from ctx.shsplit import here_strings_as_documents, split_spans

    scripts: list[tuple[int, int, str]] = []
    plain = here_strings_as_documents(stripped, scripts)
    if plain is None or not scripts:
        return False
    fed: list[bool] = []
    spans = split_spans(plain, fed=fed)
    if not spans:
        return False
    whole = classify_command(plain, policy, _depth + 1, cwd=cwd, shctx=shctx)
    if whole.get("_read_rule") or whole.get("_safety") or _is_safety_ask(whole) or \
            str(whole.get("reason") or "").startswith(_READ_REASON_HEADS):
        return False
    ctx = _shell_context_start(plain, cwd, shctx, spans, _fed_parts(fed))
    left = list(scripts)
    for index, (seg, start, end) in enumerate(spans):
        ctx = _shell_context_at(ctx, index, start)
        for item in [s for s in left if s[0] <= start and end <= s[1]]:
            left.remove(item)
            command = _here_script_command(seg, item[2])
            if command is None or _read_rule_verdict(command, policy, cwd, ctx) is not None:
                return False
        ctx = _shell_context_step(ctx, seg, index, plain)
    return not left


def _here_script_command(seg: str, script: str) -> str | None:
    """The simple command ``seg``, whose shell (or ``source`` or ``.``)
    reads the literal here-string ``script``, written with that script as
    the shell's ``-c`` script: ``seg -c SCRIPT`` where the shell's options
    allow it, else the wrappers in front and the shell with its leading
    options, without its operands (``bash /dev/fd/3`` gives ``bash -c
    SCRIPT``), and ``sh -c SCRIPT`` for ``source`` and ``.``. None when the
    script does not split or the shell is not found that way."""
    from ctx.shsplit import split_spans

    if split_spans(script.strip(_SH_BLANKS)) is None:
        return None
    command = f"{seg} -c {shlex.quote(script)}"
    words = _shell_words(command)
    argv = _unwrap_for_read(_split_redirects(words)[0])[0] if words is not None else []
    if argv and _shell_word(argv[0]) and _shell_script(argv) == script:
        return command
    full = _split_redirects(_shell_words(seg) or [])[0]
    inner = _unwrap_for_read(full)[0]
    k = len(full) - len(inner)
    if not inner or full[k:] != inner:
        return None
    if _shell_word(inner[0]):
        head = [inner[0]]
        for w in inner[1:]:
            if not w.startswith("-") or w in ("-", "--"):
                break
            head.append(w)
    elif inner[0] in ("source", "."):
        head = ["sh"]
    else:
        return None
    argv = [*full[:k], *head, "-c", script]
    if _shell_script(_unwrap_for_read(argv)[0]) != script:
        return None
    return shlex.join(argv)


def _unsplit_force_ask(whole: str) -> dict[str, Any]:
    """The ask for a shell expression ctx cannot split into its commands
    (``whole`` is the quoted expression): put to the user as written."""
    return _force_ask(
        "CTX_CONTEXT_GUARD: this shell expression cannot be split into its "
        "commands with confidence, so it is put to you as written. To run "
        f"it with bounded output: ctx run --shell -- {whole}")


def _quiet_line(spans: list[tuple[str, int, int]], main: list[tuple[int, dict[str, Any]]],
                quiet_at: list[int], bodies: bool, cwd: str | None, root: str | None) -> bool:
    """Whether a line whose parts in ``quiet_at`` need no question
    (:func:`_needs_no_question`) may run as typed, or be captured where
    only a redirection made such a part a capture: it has no here-document
    body with a substitution, and every other part runs in a directory the
    hook places and names nothing outside the workspace and no secret
    (:func:`_names_stay_in_workspace`)."""
    if bodies:
        return False
    for index, here in main:
        if index in quiet_at:
            continue
        if here.get("cwd_lost") or here.get("dir_gone") or \
                not _names_stay_in_workspace(spans[index][0], here.get("cwd") or cwd, root):
            return False
    return True


def _compound_verdict_parts(
    stripped: str, policy: dict[str, Any], _depth: int, *, cwd: str | None,
    shctx: dict[str, Any] | None = None, read_asks: list | None = None,
) -> dict[str, Any] | None:
    """The whole command's verdict from its parts, or None to classify it
    as one command (it is one simple command)."""
    from ctx.shsplit import split_spans

    whole = shlex.quote(stripped)
    body: list[bool] = []
    wrapped: list[bool] = []
    groups: list[tuple[int, int] | None] = []
    fed_flags: list[bool] = []
    owners: list[int | None] = []
    substs: list[bool] = []
    spans = split_spans(stripped, body, wrapped, groups, fed_flags, owners, substs)
    fed = _fed_parts(fed_flags)
    if spans is None:
        # Unsplittable (a here-string, ...): a `$(< f)` in it still reads f.
        reads = _SUBST_INPUT_RE.findall(stripped)
        if reads:
            verdict = _read_rule_verdict("cat " + " ".join(shlex.quote(f) for f in reads),
                                         policy, cwd, shctx)
            if verdict:
                return _reader_force_ask(verdict)
        return _here_string_read_ask(stripped, policy, _depth, cwd, shctx) or \
            _unsplit_force_ask(whole)
    if not spans:
        return dict(DECISION_ALLOW)
    if body.count(False) <= 1:
        # One simple command (a here-document, a comment, a group); the
        # substitutions in its here-document's body are judged with it
        # (classify_command).
        return None
    hard: list[tuple[str, dict[str, Any]]] = []
    # The parts capture does not take in, and of those the ones the
    # unvouched-part rule below counts: not a part that needs no question
    # (_needs_no_question), which leaves the line as typed, as in 1.9.0.
    unvouched: list[str] = []
    counted: list[str] = []
    quiet: dict[Any, bool] = {}
    quiet_at: list[int] = []  # the index of each part not counted
    # Each quiet part only its redirection made a capture: where its
    # decision is, and the decision without the redirection.
    kept: list[tuple[int, dict[str, Any], str]] = []
    decisions = []
    # Per decision, whether its output reaches the terminal for the
    # unvouched-part rule below: not a part in a word's substitution, and
    # not a part that prints nothing (_silent_part).
    printed: list[bool] = []
    # Seen per part, as the walk goes: whether the hook judged none of
    # what a substitution in its here-document's body reads.
    lost_body: set[int] = set()
    main: list[tuple[int, dict[str, Any]]] = []  # each part not in a body, with its context
    ctx = _shell_context_start(stripped, cwd, shctx, spans, fed)
    dirs = _BodyDirs(stripped, spans, groups, cwd, shctx, fed)
    # Each distinct part is classified and parsed once (a long compound
    # repeats its parts: `cat f | grep x && echo stepN` sixty times).
    seen: dict[Any, tuple[dict[str, Any], Any, Any]] = {}
    for index, (seg, start, _end) in enumerate(spans):
        ctx = _shell_context_at(ctx, index, start)
        here = dirs.at(index, ctx) if body[index] else ctx
        key = (seg, here["key"])
        hit = seen.get(key)
        if hit is None:
            got = classify_command(seg, policy, _depth + 1, cwd=cwd, part=True, shctx=here)
            part_words = _part_program(seg)
            hit = (got, part_words,
                   _plain_part_decision(seg, got, part_words, policy, _depth, cwd, here))
            seen[key] = hit
        dirs.step(index)
        ctx = _shell_context_step(ctx, seg, index, stripped)
        d, part, plain = hit
        if body[index]:
            # A substitution in a here-document's body: what it reads and the
            # safety rules count (_body_part_asks); capture and vouching are
            # the line's other parts' own.
            if _lost_read(d):
                owner = owners[index]
                if owner is not None:
                    lost_body.add(owner)
                continue
            if d.get("_safety"):
                return d
            if d.get("_read_rule") and read_asks is not None:
                read_asks.append(d)
            elif _is_safety_ask(d) or d.get("_opaque_script"):
                hard.append((seg, d))
            continue
        main.append((index, here))
        if d.get("_read_rule") and read_asks is not None:
            # Judged at the end over all parts (_compound_verdict); the walk
            # goes on with this part's own base decision. In the script of a
            # shell not named plainly, a read only a lost directory makes
            # the hook ask about is left unjudged (_lost_read), unless the
            # wrapper in front of that shell lost it (`env -C "$X" bash
            # <<EOF`, `sudo -i bash <<EOF`: _script_dir_at).
            if not (wrapped[index] and _lost_read(d) and not here.get("script_lost")):
                read_asks.append(d)
            d = d.get("_base") or dict(DECISION_ALLOW)
        prog, argv = part if part is not None else ("", [])
        decisions.append(d)
        printed.append(not substs[index] and not _silent_part(prog, argv, d))
        if d.get("_safety"):
            return d  # a rule the repo committed, a secret, an escape: as is
        if part is None:
            hard.append((seg, d))
            continue
        if d.get("decision") in ("deny", "force_ask") and not d.get("_rewrite"):
            if prog not in _INERT_PARTS and not _plain_base64_part(seg):
                hard.append((seg, d))
            continue
        # The part's decision without its redirection, where only that
        # made it a capture.
        bare: dict[str, Any] | None = None
        if _find_acts(argv) or (d.get("decision") == "allow" and prog
                                and not _vouched(prog, argv)):
            pass
        elif plain is not None:
            bare = plain
        else:
            continue
        # Where `ctx run --cwd` runs depends on what the line did before it.
        qkey = (key, start if "--cw" in seg else None)
        if qkey not in quiet:
            quiet[qkey] = _needs_no_question(seg, policy, _depth, cwd, here, stripped[:start])
        if quiet[qkey]:
            quiet_at.append(index)
            if bare is not None:
                # Only its redirection made this part a capture, and it
                # needs no question: it stays a capture, as in 1.9.0
                # (`git tag -l 2>&1 | tee tags.txt` is captured), unless
                # another part is counted below.
                kept.append((len(decisions) - 1, bare, seg))
                continue
        if bare is not None:
            # Otherwise it is judged as the part without its redirection
            # (`mkdir -p out 2>/dev/null; cat f` as `mkdir -p out; cat f`).
            decisions[-1] = bare
        unvouched.append(seg)
        if not quiet[qkey]:
            counted.append(seg)
    wrapper = _unread_wrapper(stripped, spans)
    for index, here in main:
        seg, start, end = spans[index]
        if owners[index] is not None and _script_names_secret(seg, cwd):
            return _secret_path_force_ask()
        # A read the hook does not judge (a name made at run time, a body's
        # substitution after a lost directory, a count of a file outside),
        # on a line with a wrapper 1.9.0 did not read (`sudo -n cat $(echo
        # f)`, `cd .. && time -p cat <<EOF` with `$(cat f)` in the body,
        # `time -p make; wc -l ../f`): asked about as 1.9.0 asked, since
        # capture would run it unread.
        if wrapper and (index in lost_body
                        or _wrapped_unjudged(stripped[start:end], here, policy, cwd)):
            hard.append((seg, {}))
    if wrapper and not hard and _wrapped_feeds(stripped):
        hard.append((spans[main[0][0]][0] if main else stripped, {}))
    shown_open = any(d.get("decision") != "allow" for d, shown in zip(decisions, printed) if shown)
    if quiet_at and not counted and not hard and shown_open and not _quiet_line(
            spans, main, quiet_at, any(body), cwd, policy.get("_ws_root")):
        # The line would run as typed, or be captured: only when every
        # other part names nothing outside the workspace and no secret
        # (`ctx map && python3 -c "print(open('.env').read())"` is put to
        # you, as before).
        counted.append(spans[quiet_at[0]][0])
    if counted and kept:
        # A part counts, so each part kept a capture above is judged as it
        # was before, without its redirection: `ctx job --help 2>&1 | head;
        # ctx run --help 2>&1 | head` is not asked about for the capture.
        for at, without, seg in kept:
            decisions[at] = without
            unvouched.append(seg)
        shown_open = any(d.get("decision") != "allow"
                         for d, shown in zip(decisions, printed) if shown)
    if counted and not hard and shown_open:
        # A part ctx cannot vouch for, and another whose output has no
        # proven bound (`sh -c 'x'; grep -m 1 foo big.js`): capture would
        # run the first under the wrapper's approval, and as typed the
        # second prints what it prints. The whole is put to you. A part in
        # a word's substitution prints into the word (`git commit -m
        # "$(cat <<'EOF' ...)"`), and a part that only sets the shell's
        # state prints nothing (`set -e`, `export CI=1`): neither counts.
        # A part that needs no question (a git query, `npm test > t.log
        # 2>&1`: _needs_no_question) is not counted.
        hard.append((counted[0], {}))
    if hard:
        seg, d = hard[0]
        reason = str(d.get("reason") or "")
        if reason and "unknown output bound" not in reason and "ctx run" not in reason:
            return d  # its own reason (a container escape, an in-place edit) names it
        # A command line can carry a credential; the quoted piece is cut
        # redaction-aware under the workspace policy (lazy import: rare path).
        from ctx.textutil import clip_redacting

        quoted = clip_redacting(seg.splitlines()[0], 80, _redaction_policy(policy))
        fa: dict[str, Any] = _force_ask(
            "CTX_CONTEXT_GUARD: part of this command is something ctx cannot "
            f"vouch for ({quoted!r}), so the whole is put to you "
            f"as written. To run all of it with bounded output: ctx run --shell -- {whole}")
        fa["_volume_ask"] = True
        return fa
    if unvouched:
        # Capture would run these parts under the wrapper's approval, and
        # every other part is allowed as it is: leave the command untouched
        # for the host to judge.
        return dict(DECISION_ALLOW)
    if all(d.get("decision") == "allow" for d in decisions):
        return dict(DECISION_ALLOW)
    # Every part is capturable or inert, and at least one wants capture:
    # capture the whole, verbatim. Decided here, not by the first program
    # (`git status\ncat big.log` is not a git command).
    if any(_inplace_text_edit_in(seg) for seg, _k in seen):
        return None  # the expression rules below give its own remediation
    fa = _force_ask(
        "CTX_CONTEXT_GUARD: compound shell expression with unproven output bound. "
        f"Prefer: ctx run --shell -- {whole}")
    if _steering_allows(policy):
        forever = any(part and part[1] and _follows_forever(part[1])
                      for _d, part, _plain in seen.values())
        fa["_rewrite"] = {"command": _capture_command(stripped, " --bg" if forever else ""),
                          "reason": _REWRITE_REASON}
    return fa


def _classify_command_inner(
    command: str, policy: dict[str, Any], _depth: int = 0, *, cwd: str | None = None,
    part: bool = False, shctx: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Classify a shell command string. Conservative and config-driven; not a
    shell-security parser (SPEC §11)."""
    stripped = command.strip(_SH_BLANKS)  # a leading `\v` is part of the first word
    if not stripped or _depth > 3:
        return dict(DECISION_ALLOW) if not stripped else _force_ask(
            "CTX_CONTEXT_GUARD: deeply nested shell invocation; use ctx run --shell"
        )

    has_meta = bool(_SHELL_META_RE.search(stripped))

    # `cmd > file 2>&1`: both streams redirected to a real file — console
    # output is proven small, and the follow-up read of the file is itself
    # guarded (SPEC §11.2). Pseudo-devices would defeat the redirect.
    if has_meta:
        redir = _REDIR_ALL_RE.match(stripped)
        if redir:
            target = redir.group("t1") or redir.group("t2") or ""
            if not target.startswith("/dev/") and not target.startswith("/proc/"):
                # This shortcut answers the VOLUME question and only that one:
                # `pytest > out.log 2>&1` keeps the console clean, so the
                # volume-class steering that would otherwise route it through
                # `ctx run` is legitimately satisfied. It must not also answer
                # the SAFETY question. It used to return straight out, ahead
                # of the repo-committed [guard] deny_commands check below, so
                # `denied-command > out.txt 2>&1` switched off a rule the repo
                # committed on purpose just by adding a redirect.
                denied = _deny_commands_match(redir.group("cmd") or "", policy)
                if denied is not None:
                    return _safety_deny_cmd(
                        denied, policy, original=stripped, has_meta=has_meta
                    )
                # Same lesson, second door. The deny_commands check above was
                # added because this shortcut returned ahead of a repo-
                # committed rule; it still returned ahead of the secret-path
                # guard below, so `cat .env > out.log 2>&1` was allowed while
                # `cat .env` force-asks. The redirect answers the volume
                # question only; the blanket secret guarantee holds here too.
                try:
                    inner = shlex.split(redir.group("cmd") or "")
                except ValueError:
                    inner = []
                if _names_secret_path(inner, cwd):
                    return _secret_path_force_ask()
                escape = _container_escape(inner, cwd)
                if escape is not None:
                    return _container_escape_force_ask(escape)
                return dict(DECISION_ALLOW)
        # A command is only as permitted as its least permitted part,
        # whatever joins the parts: newline, `;`, `&&`, `||`, `|`, `&`, a
        # subshell, a substitution, a here-document fed to a shell. Split
        # conservatively (ctx.shsplit), classify every part alone, and never
        # let the whole be captured -- which runs every part -- unless every
        # part could have been.
        compound = _compound_verdict(stripped, policy, _depth, cwd=cwd,
                                     shctx=shctx)
        if compound is not None:
            compound["_compound"] = "1"
            return compound

    try:
        argv = shlex.split(stripped)
    except ValueError:
        return _force_ask(
            "CTX_CONTEXT_GUARD: unparseable shell expression. "
            f"If output may be large, use: ctx run --shell -- {shlex.quote(stripped)}"
        )
    if not argv:
        return dict(DECISION_ALLOW)

    raw_argv = argv
    argv = _unwrap(argv)
    if not argv:
        return dict(DECISION_ALLOW)

    prog = os.path.basename(argv[0])

    # Already routed through ctx → allow, once the safety class has had its
    # look at what ``ctx run -- <argv>`` will actually execute. Capture is
    # a volume answer; it never makes a secret read or a container escape
    # acceptable, and the deny remediation itself points here.
    # Only when the WHOLE command is one invocation of the real ctx: a
    # compound that merely starts with ctx (`ctx stats && cat big.log`) or a
    # look-alike named ctx (`./fake/ctx dump`) is classified like any other.
    if prog == "ctx" and _is_ctx_invocation(stripped, cwd):
        inner = _ctx_run_inner(argv)
        if _names_secret_path(inner, cwd):
            return _secret_path_force_ask()
        escape = _container_escape(inner, cwd)
        if escape is not None:
            return _container_escape_force_ask(escape)
        return dict(DECISION_ALLOW)

    # Repo-configured overrides win over built-in tables.
    canonical = " ".join(argv)
    for prefix in policy.get("deny_commands", []):
        if _restricts_match(canonical, prefix):
            # Safety class: a rule the repo committed on purpose. Its wording is
            # frozen by the rule-7 invariant (tests/test_safety_invariant.py) —
            # no adaptive state may reword it, so mark it and never decay it.
            return _safety_deny_cmd(
                argv, policy, original=stripped, has_meta=has_meta
            )

    # One guard, every door. docs/TROUBLESHOOTING.md promises a BLANKET
    # guarantee that secret-bearing paths always force-ask, but the check
    # lived only in classify_read -- the native Read door -- so `head .env`,
    # `cat secrets.json` and `tail id_rsa` walked past it through the shell.
    #
    # Placed AFTER the deny_commands loop on purpose: an explicit repo-
    # committed deny is stronger than a force_ask, and putting this first
    # downgraded `echo secrets please` from deny to ask. Restricted to
    # arguments that are shaped like paths, because the regex alone matches
    # the bare WORD "secrets", which is a sentence, not a file.
    if _names_secret_path(argv, cwd):
        return _secret_path_force_ask()
    escape = _container_escape(argv, cwd)
    if escape is not None:
        return _container_escape_force_ask(escape)
    # A prefix allow/promotion applies to a single command only. When shell
    # metacharacters survived the chain/redirect handling above (e.g.
    # ``echo hi && rm -rf x``), ``shlex.split`` keeps ``&&`` as an ordinary
    # token, so ``canonical`` would still start with an allowed prefix — a
    # compound-command bypass. Prefix allows are therefore gated on
    # ``not has_meta`` (deny prefixes are not: denying more is always safe).
    if not has_meta:
        for prefix in policy.get("allow_commands", []):
            if _grants_match(canonical, prefix):
                return {**DECISION_ALLOW, "_user_allow": "1"}
        # Learned policy epoch (ctx-policy.toml): promoted signatures behave
        # exactly like allow_commands canonical prefixes. Demoted signatures
        # are checked FIRST and are never allowed via promotion (belt against
        # a conflicting or hand-edited epoch); a demoted command is not
        # denied here — it simply falls through to normal classification.
        if not any(
            # A demotion RESTRICTS (it withholds a promotion), so it matches
            # unbounded for the same reason a deny does.
            _restricts_match(canonical, p) for p in policy.get("demoted_commands", [])
        ):
            for prefix in policy.get("promoted_commands", []):
                if _grants_match(canonical, prefix):
                    return {**DECISION_ALLOW, "_user_allow": "1"}

    if _find_acts(argv):
        # `find -delete` / `-exec`: it changes files, and its output is small
        # or the gate bounds it. Capture would run it under the wrapper's
        # approval; the host judges it as typed.
        return dict(DECISION_ALLOW)

    # `bash -c '<inner>'`: classify the inner command, not the shell.
    if (prog in ("bash", "sh", "zsh", "dash", "fish") or _shell_word(argv[0])) and \
            len(argv) >= 3 and argv[1] == "-c":
        # The inner shell starts where this part runs (`cd sub && bash -c
        # 'grep -c foo f.js'` reads sub/f.js), or lost where the outer shell
        # is lost. A wrapper option in front may start it elsewhere (`env -C
        # sub bash -c ...`, `sudo -D sub`), and an OLDPWD, CDPATH or HOME
        # assigned in front changes where its cds go: there it starts lost.
        lead = raw_argv[: len(raw_argv) - len(argv)]
        outer = shctx or {"cwd": cwd, "pwd_moves": _pwd_may_change(stripped, None)}
        inner_ctx = _shell_context_start("", cwd, {**outer, "pwd_outer": _pwd_value(outer)})
        inner_ctx["vars"], inner_ctx["fors"] = {}, {}
        if any((w.startswith("-") and w != "--") or _DIR_NAME_RE.match(w) for w in lead):
            inner_ctx["cwd_lost"] = True
        inner_ctx["key"] = _ctx_key(inner_ctx)
        inner = classify_command(argv[2], policy, _depth + 1, cwd=cwd, part=part,
                                 shctx=inner_ctx)
        rw = inner.get("_rewrite")
        if isinstance(rw, dict) and "command" in rw:
            # The inner command decided the class; the capture still runs the
            # WHOLE command as typed. Rewriting to the inner string alone
            # dropped the outer shell, its environment prefix and the rest of
            # its arguments (`FOO=bar sh -c 'echo $FOO'` printed nothing).
            bg = " --bg" if " --bg " in rw["command"] else ""
            if not rw["command"].startswith("ctx run"):
                # Not a capture inside (the grep cap): its reason and note
                # describe a rewrite that is not the one that runs.
                rw["reason"] = _REWRITE_REASON
                rw.pop("context", None)
            rw["command"] = _capture_command(command, bg)
        return inner

    # Behind redirections, wherever they stand, as the Read rule reads them
    # (`2>/dev/null bash -o pipefail -c ...`, `<& 0 bash -ec ...`).
    opaque = _opaque_script_ask(stripped, _program_words(stripped, argv) if has_meta else argv)
    if opaque is not None:
        return opaque

    if prog == "xargs":
        return _deny_cmd(
            argv, policy, original=stripped, has_meta=has_meta
        )  # stdin consumer: never rewritten

    if has_meta:
        # A pipeline containing head is not automatically safe (SPEC §11.2).
        # Canonical decision stays force_ask; under rewrite steering the
        # whole expression is steered into a bounded `ctx run --shell`
        # capture instead (secret/outside-workspace force_asks never are).
        # Exception (M-K5.3): an IN-PLACE text edit inside the expression
        # (sed -i, gawk -i inplace — awk programs always carry `{}`, so
        # they land here, not in the plain-argv branch) is a mutation; a
        # capture rewrite would still mutate files, so it keeps the plain
        # force_ask with the preview-first remediation instead.
        if _inplace_text_edit_in(stripped):
            return _force_ask(
                "CTX_CONTEXT_GUARD: in-place text edit over files. A textual "
                "approximation of a structural rewrite is a bug generator — "
                "collapse the whole find-and-edit into one op: "
                "ctx rewrite '<pattern>' '<replacement>' --lang <l> --apply "
                "(previewed, generation-guarded, transactional) — or the "
                "editor's edit tool."
            )
        fa = _force_ask(
            "CTX_CONTEXT_GUARD: compound shell expression with unproven output bound. "
            f"Prefer: ctx run --shell -- {shlex.quote(stripped)}"
        )
        if _steering_allows(policy):
            bg = " --bg" if _follows_forever(argv) else ""  # fix: never-terminating piped command needs --bg too
            fa["_rewrite"] = {
                "command": _capture_command(command, bg),
                "reason": _REWRITE_REASON,
            }
        return fa

    # Bounded head/tail with explicit small -n. Under window pressure the
    # cap shrinks with the same factor as the byte budgets.
    if prog in ("head", "tail"):
        n = _extract_line_count(argv)
        if "-f" in argv or "--follow" in argv:
            return _deny(_remediation(argv))  # streaming: never rewritten
        cap = int(policy.get("_head_tail_max", _HEAD_TAIL_MAX))
        if n is not None and n <= cap:
            return dict(DECISION_ALLOW)
        decision = _deny_cmd(argv, policy, original=stripped, has_meta=has_meta)
        note = str(policy.get("_window_note", ""))
        if note:
            decision["reason"] += note
            if "_rewrite" in decision:
                decision["_rewrite"]["reason"] += note
        return decision

    span = classify_command_span(argv)
    if span in (SPAN_ALLOW, SPAN_CAPTURE):
        guard_action = choose_guard(
            {
                "bounded_command": span == SPAN_ALLOW,
                "structured_result": span == SPAN_ALLOW,
                "readonly_noisy": span == SPAN_CAPTURE,
            }
        )
        if guard_action == "allow":
            return dict(DECISION_ALLOW)
        if guard_action == "rewrite_command":
            return _deny_cmd(argv, policy, original=stripped, has_meta=has_meta)

    if prog == "git":
        sub, _git_rest = git_subcommand(argv)
        if sub in _GIT_UNBOUNDED or (
            sub in _GIT_LISTINGS and not part and not _git_listing_bounded(
                sub, _git_rest, int(policy.get("_head_tail_max", _HEAD_TAIL_MAX)))):
            return _deny_cmd(argv, policy, original=stripped, has_meta=has_meta)
        if sub == "status" and not ("--short" in argv or "-s" in argv or "--porcelain" in argv):
            return _deny_cmd(argv, policy, original=stripped, has_meta=has_meta)
        return dict(DECISION_ALLOW)

    if prog == "ls":
        if any(a.startswith("-") and "R" in a for a in argv[1:]):
            return _deny_cmd(argv, policy, original=stripped, has_meta=has_meta)
        # A glob operand (`ls src/*/*`) lists every directory it matches,
        # like -R one level at a time: captured when run on its own.
        if not part and any(not a.startswith("-") and any(ch in a for ch in "*?[")
                            for a in argv[1:]):
            return _deny_cmd(argv, policy, original=stripped, has_meta=has_meta)
        return dict(DECISION_ALLOW)

    if prog in ("python", "python3", "node", "ruby", "perl", "deno"):
        # Interpreter invocations can read anything (guard-bypass channel)
        # and emit anything; route through ctx.
        if len(argv) == 1:
            return _deny(_remediation(argv))  # bare REPL: interactive-suspect
        return _deny_cmd(argv, policy, original=stripped, has_meta=has_meta)

    if prog in _BOUNDED_CMDS:
        if choose_guard({"bounded_command": True}) == "allow":
            return dict(DECISION_ALLOW)

    if prog == "grep":
        # One file, and options that make grep print at most one line for it
        # (a count, a file name, only a status): bounded by its own options,
        # like `wc -l`, under every steering mode. It runs as typed: a match
        # cap would change the answer (`-m 25 -c` counts to 25), and a
        # capture would add a receipt to one line. Not when it also reads a
        # pattern or --exclude-from file: that line reads two files.
        # The file is where grep runs: after a `cd` earlier in the same
        # command, in the directory the hook follows (`cd sub && grep -c foo
        # f.js` counts in sub/f.js, _dir_layout). Where the directory is
        # lost, a relative file is not proven.
        one = _grep_single_file(stripped, raw_argv, argv, _shell_dir(shctx, cwd))
        if (one is not None and one[0] & _GREP_ONE_LINE_PER_FILE
                and not one[0] & _GREP_READS_FILE):
            return dict(DECISION_ALLOW)
        # A grep that prints lines is bounded (its own -m run as typed, or
        # the -m 25 cap below) only when it is the whole command line, and
        # its file is measured where the line starts. Any other line holding
        # it is captured whole: a part of a compound, a `bash -c` script.
        if _depth > 0 or part:
            one = None
        grep_cwd = cwd
        # Whether a match cap bounds the lines this grep prints: not with
        # -o, -z, -a or a long -B (_grep_m_bounds_output). Such a line is
        # neither vouched for with its own -m nor capped: it is captured
        # whole. Nor is one whose bytes the cap does not bound: -m counts
        # lines, and one line can be a 2 MB bundle (_grep_bytes_bounded,
        # which reads a file of up to _GREP_SCAN_MAX bytes to find out).
        bounded = one is not None and _grep_m_bounds_output(
            argv, int(policy.get("_head_tail_max", _HEAD_TAIL_MAX)))
        byte_max = int(policy.get("max_inline_bytes", _MAX_INLINE_BYTES_DEFAULT))
        # A grep that prints lines but already stops itself at 25 selected
        # lines or fewer (its own -m N, no trailing context, which -m does
        # not stop): the line the cap below would make. It runs as typed, so
        # where the capped line goes out as a refusal (agy before 1.5.4,
        # dsh) re-running it as the refusal says is not refused again.
        own_cap = _grep_own_cap(argv) if bounded else None
        if (one is not None and own_cap is not None and _steering_allows(policy)
                and not one[0] & (_GREP_ONE_LINE_PER_FILE | _GREP_TRAILING_CONTEXT)
                and _grep_bytes_bounded(argv, one[1], grep_cwd, own_cap, byte_max)):
            return dict(DECISION_ALLOW)
        # Any other single-file grep gets a match cap injected instead of a
        # reroute: the command as typed, with -m 25 after the word grep. The
        # note says what that leaves out and how to get it; it rides as
        # context too, because Claude Code shows the model no reason on a
        # rewrite, and is dropped wherever the rewrite is withheld
        # (_untouched). A host whose rewrite does not bring the note to the
        # model (_rewrite_note_reaches_model: opencode, hermes, omp, and
        # Antigravity 1.5.4+) gets no cap: the line is captured whole.
        capped = (_grep_single_file_rewrite(stripped, raw_argv, argv, one)
                  if bounded and _steering_allows(policy)
                  and _rewrite_note_reaches_model(policy) else None)
        if capped and one is not None and _grep_bytes_bounded(
                argv, one[1], grep_cwd, _GREP_MATCH_CAP, byte_max):
            run, count = capped
            note = _grep_cap_note(stripped, count, inverted="v" in one[0])
            decision = _deny(_remediation(argv))
            decision["_rewrite"] = {"command": run, "reason": note, "context": note}
            return decision

    if prog in _TEXT_TOOLS:
        if _text_tool_inplace(prog, argv):
            return _force_ask(
                "CTX_CONTEXT_GUARD: in-place text edit over files. A textual "
                "approximation of a structural rewrite is a bug generator — "
                "collapse the whole find-and-edit into one op: "
                "ctx rewrite '<pattern>' '<replacement>' --lang <l> --apply "
                "(previewed, generation-guarded, transactional); for plain-text "
                f"targets, capture it: ctx run -- {' '.join(shlex.quote(a) for a in argv)}"
            )
        return _deny_cmd(
            argv, policy, original=stripped, has_meta=has_meta
        )  # read-only: bounded capture via ctx run

    if prog in _UNBOUNDED_CMDS:
        if choose_guard({"flood_command": True}) == "rewrite_command":
            return _deny_cmd(argv, policy, original=stripped, has_meta=has_meta)

    if prog in _TEXT_READERS and not part:
        # Read-only: captured like cat. A form that writes a file, runs a
        # program, reads an operand list, names a workspace script, carries an
        # environment prefix or reads outside the workspace (a device never
        # ends) falls through to the unknown-command policy. `seq` is sized
        # from its own arguments.
        verdict = ("unknown" if _unquoted_expansion(stripped)
                   else _text_reader_verdict(prog, raw_argv, argv, cwd, policy))
        if verdict == "secret":
            return _secret_path_force_ask()
        if verdict == "allow":
            return dict(DECISION_ALLOW)
        if verdict == "capture":
            return _deny_cmd(argv, policy, original=stripped, has_meta=has_meta)

    # Unknown command → configured policy.
    return _unknown_command(prog, argv, policy, stripped, has_meta)


def _unknown_command(prog: str, argv: list[str], policy: dict[str, Any],
                     stripped: str, has_meta: bool) -> dict[str, Any]:
    """The configured ``unknown_command`` disposition."""
    unknown = policy.get("unknown_command", "force_ask")
    if unknown == "allow" or policy.get("mode") == "advisory":
        return dict(DECISION_ALLOW)
    if unknown == "deny":
        return _deny_cmd(argv, policy, original=stripped, has_meta=has_meta)
    words = _remediation_words(argv, stripped)
    fa: dict[str, Any] = _force_ask(
        f"CTX_CONTEXT_GUARD: unknown output bound for {prog!r}. "
        f"If output may be large, run: {_ctx_run_line(words)}"
    )
    fa["_volume_ask"] = True
    return fa


def _short_cluster_has(arg: str, letter: str) -> bool:
    return arg.startswith("-") and not arg.startswith("--") and letter in arg[1:]


def _text_reader_writes(prog: str, argv: list[str]) -> bool:
    """Is this text-reader invocation more than a plain read? It writes a
    file (``sort -o F``, BSD ``base64 -o F``, any abbreviation of
    ``--output`` -- GNU accepts ``--out=``, ``--o=``), runs a program
    (``sort --compress-program``, ``--co…``), takes its operands from a
    file (``sort --files0-from``, ``--fi…``: the secret-path check never
    sees those names), or is ``uniq IN OUT``. Conservative: a short-option
    cluster holding ``o`` counts as a writer (a false positive only asks)."""
    args = argv[1:]
    if prog in ("sort", "base64"):
        for a in args:
            if a == "--":
                return False
            if a.startswith("--o") or _short_cluster_has(a, "o"):
                return True
            if prog == "sort" and a.startswith(("--co", "--fi")):
                return True
        return False
    if prog == "uniq":
        operands: list[str] = []
        skip = only_operands = False
        for a in args:
            if skip:
                skip = False
            elif only_operands or a == "-" or not a.startswith("-"):
                operands.append(a)
            elif a == "--":
                only_operands = True
            elif a in ("-f", "-s", "-w", "--skip-fields", "--skip-chars", "--check-chars"):
                skip = True
        return len(operands) >= 2
    return False


#: Paths that are never workspace files: devices and kernel views. Reading
#: one may never end (`/dev/zero`); `ctx run` stores at most its cap of it.
_NOT_FILES = ("/dev/", "/proc/", "/sys/")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_NUMBER_RE = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")
#: Largest `seq` output captured; more is judged as an unknown command.
_SEQ_CAPTURE_MAX = 1_000_000


def _seq_lines(argv: list[str]) -> int | None:
    """Lines ``seq`` prints, from its own arguments, or None when they do
    not size it (``inf``, a step of 0, a format option, not numbers)."""
    operands: list[float] = []
    args = argv[1:]
    i = 0
    while i < len(args):
        a = args[i]
        if _NUMBER_RE.match(a):
            operands.append(float(a))
        elif a in ("-w", "--equal-width"):
            pass
        else:  # -s/--separator and -f/--format size the output themselves
            return None  # -f/--format, an abbreviation, or not a number
        i += 1
    if not 1 <= len(operands) <= 3:
        return None
    first, step, last = (1.0, 1.0, operands[0]) if len(operands) == 1 else (
        (operands[0], 1.0, operands[1]) if len(operands) == 2 else tuple(operands))
    if step == 0:
        return None
    n = (last - first) / step
    if n != n or n in (float("inf"), float("-inf")):
        return None
    return 0 if n < 0 else int(n) + 1


def _operand_outside(argv: list[str], cwd: str | None, root: str | None) -> bool:
    """Does any path-shaped operand leave the workspace? An argument with a
    ``/``, a leading ``~`` or a bare ``..``, resolved against ``cwd``; a
    device or kernel path always counts. Option values count too (``cut -d
    / -f1`` only asks)."""
    for a in argv[1:]:
        if a.startswith("-") and a != "-":
            if "=" not in a:
                continue
            a = a.split("=", 1)[1]
        if not ("/" in a or a.startswith("~") or a == ".."):
            continue
        p = _physical_path(cwd or root, os.path.expanduser(a))
        if p is None:
            return True  # not a path the hook can place (_physical_path)
        # The name as written counts too: `/dev/stdin` resolves to whatever
        # the hook's own standard input is.
        for q in (p, os.path.expanduser(a)):
            if q.startswith(_NOT_FILES) or q in ("/dev", "/proc", "/sys"):
                return True
        if root and _path_outside(p, root):
            return True
    return False


_GLOB_CHARS = frozenset("*?[")


def _unquoted_expansion(command: str) -> bool:
    """Does the raw command line hold anything the shell would expand or
    redirect -- a glob character, a brace, ``$``, a backtick or ``<``
    outside quotes, or a ``~user`` -- so that what runs is not what the
    tokens say? Judged on the raw string, because ``shlex`` drops the
    quotes: in ``cut -d '*' f`` and ``cut -d * f`` it yields the same
    token, but only the second is a glob. A small quote-state scan:
    single quotes make everything literal, double quotes keep ``$`` and
    backtick live, a backslash makes the next character literal."""
    quote = ""
    i = 0
    while i < len(command):
        ch = command[i]
        if quote == "'":
            if ch == "'":
                quote = ""
        elif ch == "\\":
            i += 1
        elif quote == '"':
            if ch == '"':
                quote = ""
            elif ch in "$`":
                return True
        elif ch in "'\"":
            quote = ch
        elif ch in _GLOB_CHARS or ch in "{}$`<":
            return True
        elif ch == "~" and (i == 0 or command[i - 1] in " \t=:") and \
                i + 1 < len(command) and command[i + 1] not in " \t/":
            return True  # ~user/...: another user's home
        i += 1
    return False


def _operands_resolve(argv: list[str], cwd: str | None, root: str | None) -> str:
    """Judge every operand that names an existing file by where it really
    is (``realpath``: a link inside the workspace may point anywhere).
    ``capture`` when all stay in the workspace, ``secret`` for a secret
    path, else ``unknown``. Only existing operands are resolved."""
    for a in argv[1:]:
        if a == "-" or (a.startswith("-") and "=" not in a):
            continue
        if a.startswith("-"):
            a = a.split("=", 1)[1]
        real = _physical_path(cwd or root, a)
        if real is None:
            return "unknown"  # not a path the hook can place (_physical_path)
        if not os.path.exists(real):
            continue
        if real.startswith(_NOT_FILES) or real in ("/dev", "/proc", "/sys"):
            return "unknown"
        if _is_secret_path(real, root):
            return "secret"
        if root and _path_outside(real, root):
            return "unknown"
    return "capture"


def _brace_alternatives(word: str, limit: int = 64) -> list[str] | None:
    """The words a brace expression stands for (``{a,/etc/x}`` -> ``a``,
    ``/etc/x``), so each is judged as a path; None when it cannot be
    expanded with confidence (a ``{1..9}`` range, unbalanced, too many)."""
    out = [word]
    for _ in range(8):
        nxt: list[str] = []
        changed = False
        for w in out:
            start = w.find("{")
            depth, end, commas = 0, -1, []
            for i in range(start, len(w)) if start != -1 else ():
                ch = w[i]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = i
                        break
                elif ch == "," and depth == 1:
                    commas.append(i)
            if start == -1:
                nxt.append(w)
                continue
            if end == -1:
                return None
            inner = w[start + 1:end]
            if ".." in inner and not commas:
                return None
            if not commas:
                nxt.append(w)  # `{}` or `{x}`: literal to the shell
                continue
            cuts = [start] + commas + [end]
            for a, b in zip(cuts, cuts[1:]):
                nxt.append(w[:start] + w[a + 1:b] + w[end + 1:])
            changed = True
        out = nxt
        if len(out) > limit:
            return None
        if not changed:
            # A comma left inside braces is a group this scan did not open
            # (`{x}{a,/etc/x}`): not judged with confidence.
            return None if any("{" in w and "," in w for w in out) else out
    return None


#: The one rule for a file a tool or command is about to read (docs/
#: TROUBLESHOOTING.md, "One rule for every read"). The Read guard
#: (classify_read) and every shell reader (_apply_read_rule) ask it, so a
#: file gets the same decision through either door. In order: a secret path;
#: anything that is not a regular file or a directory (a device, FIFO,
#: socket); inside the workspace (links resolved); inside a directory the
#: host handed this session (its tool-results directory, the scratchpad the
#: payload names); anything else is outside.
def _allowed_outside_read_prefix(real_path: str) -> bool:
    """True when ``real_path`` sits under an explicit non-root, non-home
    directory listed in ``CTX_ALLOW_OUTSIDE_READ_PREFIXES``.

    Always evaluated *after* secret-path and non-regular-file checks, so
    credential paths and devices remain guarded regardless of prefix."""
    raw = os.environ.get("CTX_ALLOW_OUTSIDE_READ_PREFIXES", "")
    if not raw:
        return False
    home = _account_home()
    home_real = os.path.abspath(os.path.realpath(home)) if home else ""
    for entry in raw.split(os.pathsep):
        entry = entry.strip()
        if not entry:
            continue
        try:
            norm = os.path.abspath(os.path.realpath(os.path.expanduser(entry)))
        except (OSError, ValueError):
            continue
        parts = [p for p in norm.split(os.sep) if p]
        if len(parts) < 2:
            continue  # refuse `/` or single top-level directory
        if home_real and _is_ancestor_or_same(norm, home_real):
            continue  # refuse home itself or any ancestor of home
        if real_path == norm or real_path.startswith(norm + os.sep):
            return True
    return False


def _passthrough_filenames() -> frozenset[str]:
    raw = os.environ.get("CTX_PASSTHROUGH_FILENAMES", "")
    if not raw:
        return frozenset()
    return frozenset(tok.strip() for tok in raw.split(",") if tok.strip())


#: Links in the kernel's process view (``/proc/self/cwd``, ``/proc/PID/root``,
#: ``/proc/self/fd/N``, and ``/dev/fd``, ``/dev/stdin`` that point into it)
#: name the directories and files of the process that opens them: the
#: reader, not this hook. A path that reaches them is not resolved here.
_PROC_VIEW = "/proc"
#: Symbolic links followed in one path before it is given up (the kernel's
#: own limit, past which it fails with ELOOP).
_LINKS_MAX = 40


def _physical_path(base: str | None, word: str) -> str | None:
    """The one resolver for a path the hook judges as inside or outside the
    workspace: ``word`` joined to the directory ``base`` and resolved as the
    kernel opens it, one component at a time, so a ``..`` after a symbolic
    link climbs from where the link points (``link/../f`` with ``link ->
    /x/y`` is ``/x/f``). A missing tail stays lexical, which the kernel
    fails on. Never a ``normpath``: that drops ``link/..`` as text and
    judges the workspace's own ``f``. ``base`` None is the hook's own
    directory.

    None, which every caller treats as a path it cannot place (asked about),
    when the path is not one the hook can resolve as the reader will: it
    holds a NUL or a lone surrogate (no file has that name; a host may run
    another one), it reaches ``/proc`` (:data:`_PROC_VIEW`), as written or
    through a link, or it follows more than :data:`_LINKS_MAX` links."""
    try:
        path = os.path.join(base or os.getcwd(), word)
    except OSError:
        return None  # the hook's own directory is gone
    if "\0" in path or any("\ud800" <= ch <= "\udfff" for ch in path):
        return None
    todo = [c for c in path.split("/") if c][::-1]
    at, links = "/", 0
    while todo:
        name = todo.pop()
        if name == ".":
            continue
        if name == "..":
            at = os.path.dirname(at)  # `at` is physical: its parent is too
            continue
        step = os.path.join(at, name)
        if step == _PROC_VIEW or step.startswith(_PROC_VIEW + "/"):
            return None
        try:
            st = os.lstat(step)
        except OSError:
            at = step  # missing or unreadable: the rest stays lexical
            continue
        except ValueError:
            return None
        if not stat.S_ISLNK(st.st_mode):
            at = step
            continue
        links += 1
        if links > _LINKS_MAX:
            return None
        try:
            target = os.readlink(step)
        except OSError:
            at = step
            continue
        if target.startswith("/"):
            at = "/"
        todo.extend([c for c in target.split("/") if c][::-1])
    return at


def _read_path_class(path_abs: str, root: str | None,
                     trusted: dict[str, Any] | None = None) -> str | None:
    """``secret``, ``not_file``, ``outside`` or None for an ordinary read.
    The same answers as _is_secret_path and _path_outside, with each path
    resolved once (a reader with fifty operands pays fifty, not 150). Where
    it is is judged by :func:`_physical_path` alone; the lexical form only
    adds a secret name it spells (``x/../.env``)."""
    try:
        expanded = os.path.expanduser(path_abs)
        literal = os.path.abspath(expanded)
    except (OSError, ValueError):
        return "outside" if root else None
    real = _physical_path(None, expanded)
    top = _real_root(root) if root else None
    if real is None:
        # Not a path the hook can place (a NUL, a lone surrogate, /proc):
        # outside, unless its name, or where this process resolves it,
        # is a secret one.
        return "secret" if _SECRET_PATH_RE.search(_scoped_to(literal, top)) or \
            _is_secret_path(literal, root) else ("outside" if root else None)
    if _SECRET_PATH_RE.search(_scoped_to(literal, top)) or \
            _SECRET_PATH_RE.search(_scoped_to(real, top)):
        return "secret"
    try:
        st = os.stat(real)
    except (OSError, ValueError):
        st = None
    if st is not None:
        import stat as _st

        if not (_st.S_ISREG(st.st_mode) or _st.S_ISDIR(st.st_mode)):
            return "not_file"
    if not top or real == top or real.startswith(top + os.sep):
        return None
    if trusted and _in_trusted_dir(path_abs, trusted):
        return None
    if _allowed_outside_read_prefix(real):
        return None
    return "outside"


def _scoped_to(p: str, top: str | None) -> str:
    """``p`` relative to the real workspace root when inside it, else whole."""
    if top and (p == top or p.startswith(top + os.sep)):
        return os.path.relpath(p, top).replace("\\", "/")
    return p.replace("\\", "/")


_REAL_ROOTS: dict[str, str] = {}


def _real_root(root: str) -> str:
    """``realpath(root)``, once per hook call per root."""
    real = _REAL_ROOTS.get(root)
    if real is None:
        real = _REAL_ROOTS[root] = os.path.abspath(os.path.realpath(root))
    return real


def _account_home() -> str:
    """The account's home from the OS account database, never ``$HOME``: the
    source ctx.config.account_home uses for the picker, read directly here
    because ctx.config is too heavy to import on the hook's hot path."""
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_dir or ""
    except (ImportError, KeyError, OSError):
        return ""


def _is_ancestor_or_same(a: str, b: str) -> bool:
    """Is directory ``a`` equal to, or above, ``b``?"""
    a = a.rstrip(os.sep) or os.sep
    return b == a or b.startswith(a if a.endswith(os.sep) else a + os.sep)


def _trusted_dirs(payload: dict[str, Any], ws_root: str | None = None) -> dict[str, Any]:
    """Directories the host handed this session: Claude Code's own
    ``<config>/projects/<project>/<session_id>/tool-results/`` (the location
    _host_full_output trusts) and the scratchpad the payload names -- the
    latter only when it is at least three components deep and neither the
    workspace, the home directory nor an ancestor of either."""
    out: dict[str, Any] = {"session": "", "projects": "", "dirs": []}
    session = str(payload.get("session_id") or "")
    if session and "/" not in session and session not in (".", ".."):
        config = (os.environ.get("CLAUDE_CONFIG_DIR")
                  or os.path.join(os.path.expanduser("~"), ".claude"))
        out["session"] = session
        out["projects"] = os.path.realpath(os.path.join(config, "projects"))
    guarded = [os.path.realpath(d) for d in (ws_root, _account_home(),
                                             os.environ.get("HOME")) if d]
    for key in ("scratchpad_dir", "scratchpadDir", "scratchpad_path"):
        v = payload.get(key)
        if not (isinstance(v, str) and os.path.isabs(v)):
            continue
        real = os.path.realpath(v)
        if len([c for c in real.split(os.sep) if c]) < 3:
            continue
        if any(_is_ancestor_or_same(real, g) for g in guarded):
            continue
        out["dirs"].append(real)
    return out


def _in_trusted_dir(path_abs: str, trusted: dict[str, Any]) -> bool:
    if "dirs" not in trusted and "_payload" in trusted:
        trusted.update(_trusted_dirs(trusted["_payload"], trusted.get("_root")))
    real = os.path.realpath(path_abs)
    for d in trusted.get("dirs") or ():
        if real == d or real.startswith(d + os.sep):
            return True
    projects, session = trusted.get("projects"), trusted.get("session")
    if projects and session and real.startswith(projects + os.sep):
        parts = os.path.relpath(real, projects).split(os.sep)
        return len(parts) >= 4 and parts[1] == session and parts[2] == "tool-results"
    return False


#: Shell programs that print what is in the files they are given, for this
#: rule only (how they are captured or allowed otherwise is unchanged). Option
#: letters that take a value, per program, so a value (``cut -d /``, ``head
#: -n 5``) is not mistaken for a file.
_READER_VALUE_OPTS = {
    "cat": "", "tac": "s", "head": "nc", "tail": "ncs", "less": "bhjkoOpPtTxyz",
    "more": "n", "grep": "ABCDdefm", "egrep": "ABCDdefm", "fgrep": "ABCDdefm",
    "rg": "ABCEefgjMmrTt", "ag": "ABCGgm", "ack": "ABCgm",
    "awk": "fvFEil", "gawk": "fvFEil", "mawk": "fvF", "nawk": "fvF",
    "sed": "efl", "strings": "netT", "xxd": "lscgoC", "od": "AjNtSw", "hexdump": "nsef",
    "nl": "bdfhilnsvw", "fold": "w", "fmt": "wpg", "column": "scoNRWHOEdlr", "paste": "d",
    "comm": "", "seq": "sf", "sort": "ktoST", "cut": "bcdf", "uniq": "fsw", "base64": "w",
    "rev": "", "expand": "t", "unexpand": "t",
    "diff": "CDFILSUWX", "jq": "L", "yq": "IoMpP", "zcat": "", "bzcat": "", "xzcat": "",
    "gzip": "S", "bat": "lHmrp",
}
_FILE_READERS = frozenset(_READER_VALUE_OPTS)
#: Readers whose first operand is a pattern or program, not a file, unless
#: one is given by option (-e/-f, --regexp/--expression/--file).
_PATTERN_FIRST = frozenset({"grep", "egrep", "fgrep", "rg", "ag", "ack",
                            "awk", "gawk", "mawk", "nawk", "sed", "jq", "yq"})
_READER_LONG_VALUES = frozenset({
    "--lines", "--bytes", "--regexp", "--file", "--expression", "--max-count",
    "--after-context", "--before-context", "--context", "--field-separator",
    "--assign", "--key", "--delimiter", "--fields", "--characters", "--width",
    "--separator", "--format", "--glob", "--type", "--type-not", "--sleep-interval",
    "--pid", "--label", "--include", "--exclude", "--exclude-dir", "--indent",
    "--from-file", "--language", "--theme", "--line-range", "--highlight-line",
    "--exclude-from",
})
#: diff's long options whose value is a file diff reads, each with the
#: shortest abbreviation GNU diff 3.10 takes for it (``--exclude`` is
#: another option, ``--f`` and ``--t`` are ambiguous); ``-X FILE`` is the
#: short form of the first.
_DIFF_FILE_OPTS = {"exclude-from": "exclude-", "from-file": "fr", "to-file": "to"}
#: diff's long options whose value is optional: given only as ``=NUM``,
#: never as the next word, which stays an operand (``diff --context
#: ../a b`` compares ../a and b).
_DIFF_OPTIONAL_VALUES = frozenset({"--context", "--unified"})
#: jq options that take two values; the second of --slurpfile/--rawfile is a
#: file it reads.
_JQ_TWO_VALUES = {"--arg": False, "--argjson": False, "--slurpfile": True,
                  "--rawfile": True}


def _reader_operands(prog: str, argv: list[str]) -> list[str]:
    """The files a reader invocation opens: its file operands, plus the
    script file of ``-f``/``--file`` for the pattern-first tools, grep's
    ``--exclude-from`` list, rg's ``--ignore-file``, and diff's
    ``--exclude-from``/``-X`` list and ``--from-file``/``--to-file``
    (:data:`_DIFF_FILE_OPTS`, abbreviations included; diff's ``--context``
    and ``--unified`` take no next word). For grep the line is also read as grep itself parses it
    (:func:`_grep_reads`: ``--exclude-f=F``, ``-cfF``), and every file
    either parse names is judged."""
    values = _READER_VALUE_OPTS.get(prog, "")
    pattern_first = prog in _PATTERN_FIRST
    files: list[str] = []
    positional: list[str] = []
    script_given = False
    only = False
    i = 1
    while i < len(argv):
        a = argv[i]
        if only or a == "-" or not a.startswith("-"):
            positional.append(a)
        elif a == "--":
            only = True
        elif a.startswith("--"):
            name, eq, val = a.partition("=")
            if prog == "jq" and name in _JQ_TWO_VALUES:
                if _JQ_TWO_VALUES[name] and i + 2 < len(argv):
                    files.append(argv[i + 2])
                i += 3
                continue
            if name in ("--regexp", "--expression", "--file", "--from-file"):
                script_given = True
            diff_file = prog == "diff" and any(
                name[2:].startswith(least) and full.startswith(name[2:])
                for full, least in _DIFF_FILE_OPTS.items())
            rg_file = prog == "rg" and name == "--ignore-file"
            if (not eq and (name in _READER_LONG_VALUES or diff_file or rg_file)
                    and not (prog == "diff" and name in _DIFF_OPTIONAL_VALUES)
                    and i + 1 < len(argv)):
                i += 1
                val = argv[i]
            if (diff_file or rg_file) and val:
                files.append(val)
            if name in ("--file", "--from-file", "--exclude-from") and pattern_first and val:
                files.append(val)
        else:
            for j, ch in enumerate(a[1:], start=1):
                if ch in values:
                    val = a[j + 1:]
                    if not val and i + 1 < len(argv):
                        i += 1
                        val = argv[i]
                    if pattern_first and ch in "ef" and prog not in ("jq", "yq"):
                        script_given = True
                        if ch == "f" and val:
                            files.append(val)
                    if prog == "diff" and ch == "X" and val:
                        files.append(val)
                    break
                if prog == "jq" and ch == "f":
                    script_given = True  # jq -f FILE: the filter is a file operand
        i += 1
    if pattern_first and not script_given and positional:
        drop = 1
        if prog == "yq" and positional[0] in ("e", "eval", "ea", "eval-all"):
            drop = 2
        positional = positional[drop:]
    if prog in ("awk", "gawk", "mawk", "nawk"):
        positional = [a for a in positional if not _ENV_ASSIGN_RE.match(a)]
    out = files + [a for a in positional if a != "-"]
    if prog in ("grep", "egrep", "fgrep"):
        out += [a for a in _grep_reads(argv) if a not in out]
    return out


def _gzip_prints(argv: list[str]) -> bool:
    """``gzip -dc``/``-cd`` (any spelling): decompress to stdout, a read."""
    flags = "".join(a[1:] for a in argv[1:] if a.startswith("-") and not a.startswith("--"))
    longs = {a for a in argv[1:] if a.startswith("--")}
    return (("d" in flags or "--decompress" in longs or "--uncompress" in longs)
            and ("c" in flags or "--stdout" in longs or "--to-stdout" in longs))


#: Wrappers unwrapped for this rule, with the options that take a value.
#: ``sudo``/``doas`` (and ``run0``/``pkexec``) also mark the read elevated.
#: sudo, doas and time are read with ``gate_policy``'s table, which also
#: knows their long options (``sudo --user root``: root is not the program).
_READ_WRAPPERS = {
    "sudo": "aCcDgpRrTtUu", "doas": "aCu", "run0": "uDg", "pkexec": "",
    "env": "uSCP", "nice": "n", "ionice": "cnp", "exec": "a", "builtin": "",
    "command": "", "nohup": "", "time": "fo", "stdbuf": "ioe", "timeout": "ks",
    "setsid": "", "chrt": "", "taskset": "", "xvfb-run": "nsefpa", "unbuffer": "",
}
#: Long options of the other wrappers here (GNU nice, timeout and stdbuf,
#: util-linux ionice, systemd's run0) with whether each takes the next word
#: as its value when none is attached with ``=``: ``timeout --signal KILL
#: 5 head ../x`` runs head, not the program KILL. An abbreviation
#: getopt_long takes is resolved against each table (``--sig KILL``).
_READ_WRAPPER_LONG: dict[str, dict[str, bool]] = {
    "nice": {"adjustment": True, "help": False, "version": False},
    "timeout": {"foreground": False, "kill-after": True, "preserve-status": False,
                "signal": True, "verbose": False, "help": False, "version": False},
    "ionice": {"class": True, "classdata": True, "pid": True, "pgid": True, "uid": True,
               "ignore": False, "help": False, "version": False},
    "stdbuf": {"input": True, "output": True, "error": True, "help": False, "version": False},
    "run0": {"no-ask-password": False, "machine": True, "unit": True, "property": True,
             "description": True, "slice": True, "slice-inherit": False, "user": True,
             "group": True, "nice": True, "chdir": True, "setenv": True, "background": True,
             "shell-prompt-prefix": True, "help": False, "version": False},
}
_ELEVATING = frozenset({"sudo", "doas", "run0", "pkexec"})


def _read_wrapper_long(prog: str, name: str) -> tuple[str | None, bool]:
    """``(full name, takes the next word)`` for wrapper ``prog``'s option
    ``--NAME``: :data:`_READ_WRAPPER_LONG`, or ``gate_policy``'s table for
    sudo, doas and time; ``(None, False)`` for an option neither knows."""
    longs = _READ_WRAPPER_LONG.get(prog)
    if longs is None:
        return gate_policy.wrapper_long_option(prog, name)
    matches = [full for full in longs if full.startswith(name)] if name else []
    full = name if name in longs else (matches[0] if len(matches) == 1 else None)
    return full, bool(full is not None and longs[full])
#: The wrappers that run the program in another directory, and their short
#: option for it (``sudo -D DIR``, ``run0 -D DIR``; both also spell it
#: ``--chdir``). env's is read by its own parse (``gate_policy.env_options``).
_READ_WRAPPER_CHDIR = {"sudo": "D", "run0": "D"}


def _unwrap_for_read(argv: list[str]) -> tuple[list[str], bool, list[str]]:
    """``argv`` with wrapper programs, their options and environment
    assignments removed; whether any of them elevates; and the directories
    they move the program to, in order, each relative to the one before
    (``env -C DIR``, ``env --chdir=DIR`` and every other spelling env takes,
    ``sudo -D DIR``, ``run0 --chdir DIR``, and the target user's home for
    ``sudo -i``/``--login``: root's, or that of ``-u USER``, ``/`` when the
    account database does not name it). ``command -v`` names a program
    without running it: nothing is read."""
    inner, elevated, moved, _login = _unwrap_wrappers(argv)
    return inner, elevated, moved


def _unwrap_wrappers(argv: list[str]) -> tuple[list[str], bool, list[str], bool]:
    """:func:`_unwrap_for_read`, and whether a wrapper runs the program
    through the target user's login shell (``sudo -i``, ``sudo --login``),
    which reads that user's profile first."""
    elevated = False
    any_login = False
    moved: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        prog = os.path.basename(tok)
        if _ENV_ASSIGN_RE.match(tok) or tok == "!":
            i += 1
            continue
        if prog not in _READ_WRAPPERS:
            break
        elevated = elevated or prog in _ELEVATING
        values = gate_policy.wrapper_short_valued(prog) or _READ_WRAPPERS[prog]
        login, user = False, "root"
        i += 1
        if prog == "env":
            end, chdir, _altpath = gate_policy.env_options(argv, i)
            if end is not None:  # with -S the words below are skipped as before
                if chdir is not None:
                    moved.append(chdir)
                i = end
                continue
        while i < len(argv):
            a = argv[i]
            if a == "--":
                i += 1
                break
            if prog == "env" and _ENV_ASSIGN_RE.match(a):
                i += 1
                continue
            if not a.startswith("-") or a == "-":
                break
            if prog == "command" and a in ("-v", "-V"):
                return [], elevated, moved, any_login
            if a.startswith("--"):
                name, eq, value = a[2:].partition("=")
                i += 1
                full, valued = _read_wrapper_long(prog, name)
                moves = prog in _READ_WRAPPER_CHDIR and full == "chdir"
                if not eq and valued:
                    value = argv[i] if i < len(argv) else ""
                    i += 1  # `sudo --user root`: root is the value, not the program
                if moves:
                    moved.append(value)
                if prog == "sudo":
                    login = login or full == "login"
                    user = value if full == "user" else user
                continue
            i += 1
            for j in range(1, len(a)):  # a cluster ends at a letter with a value
                login = login or (prog == "sudo" and a[j] == "i")
                if a[j] in values:
                    value = a[j + 1:]
                    if not value:
                        value = argv[i] if i < len(argv) else ""
                        i += 1
                    if a[j] == _READ_WRAPPER_CHDIR.get(prog):
                        moved.append(value)
                    if prog == "sudo" and a[j] == "u":
                        user = value
                    break
        if login:
            # sudo -i runs the program from the target user's home
            # (`sudo -i head .bash_history` reads /root/.bash_history).
            home = os.path.expanduser("~" + user) if user else ""
            moved.append(home if os.path.isabs(home) else os.sep)
            any_login = True
        if prog in ("timeout", "chrt", "taskset") and i < len(argv):
            i += 1  # the duration, priority or mask
    return argv[i:], elevated, moved, any_login


#: A redirection as a word: its descriptor (digits, or bash's ``{name}``),
#: the operator, and the target when it is written on (``2>&1``, ``<f``).
_REDIR_TOKEN_RE = _LazyRe(
    r"^(\d*|&|\{[A-Za-z_][A-Za-z0-9_]*\})(>>|>\||>&|>|<<<|<<-?|<>|<&|<)(.*)$", re.S)


class _Redirect(str):
    """A redirection operator the shell reads (:func:`_shell_words`)."""

    __slots__ = ()


class _ShellWords(list):
    """Words from :func:`_shell_words`: only a :class:`_Redirect` in it is a
    redirection; a quoted word that looks like one (``'>'``) is a word."""

    __slots__ = ()


def _shell_words(text: str) -> list[str] | None:
    """The words of a simple command as the shell splits them, quotes
    taken out: each redirection operator a word of its own (with its
    descriptor, ``2>``, ``{fd}<``) and its target the next word, wherever
    the operator stands (``<& 0 . s.sh``, ``source<f s.sh``, ``cat<f x``),
    and a quoted word that only looks like one left a word (``head '>'
    f``). None when the text does not split."""
    from ctx.shsplit import space_redirections

    text = _shell_text(text)
    # A character the text does not hold marks the operators.
    mark = next((c for c in "\0\ue000\ue001" if c not in text), None)
    spaced = space_redirections(text, mark, quote_units=True) if mark else None
    if spaced is None or mark is None:
        return None
    try:
        words = shlex.split(spaced)
    except ValueError:
        return None
    out = _ShellWords()
    for w in words:
        out.append(_Redirect(w.removeprefix(mark)) if w.startswith(mark) else w)
    return out


def _redirect_at(words: list[str], i: int):
    """The match of :data:`_REDIR_TOKEN_RE` for ``words[i]`` when it is a
    redirection, else None. In a :func:`_shell_words` list only an operator
    the shell reads is one."""
    if isinstance(words, _ShellWords) and not isinstance(words[i], _Redirect):
        return None
    return _REDIR_TOKEN_RE.match(words[i])


def _split_redirects(argv: list[str]) -> tuple[list[str], list[str]]:
    """``argv`` without its redirections, and the files redirected INTO the
    command (``< f``, ``<> f``). An output target is never a read, nor is
    the descriptor ``<&`` copies (``<& 0``; a name there is an error)."""
    out: list[str] = []
    inputs: list[str] = []
    i = 0
    while i < len(argv):
        m = _redirect_at(argv, i)
        if not m:
            out.append(argv[i])
            i += 1
            continue
        op, rest = m.group(2), m.group(3)
        if not rest and i + 1 < len(argv):
            target = argv[i + 1]
            i += 2
        else:
            target = rest
            i += 1
        if op in ("<", "<>") and target:
            inputs.append(target)
    return out, inputs


#: A loop header that binds NAME to its words: ``for NAME in WORDS; do``
#: (each in turn) or ``select NAME in WORDS; do`` (the one chosen).
_FOR_RE = _LazyRe(
    r"\b(?:for|select)\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+([^;\n]*?)\s*(?:;|\n)\s*do\b")
_VAR_REF_RE = _LazyRe(
    r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-=+?])([^}$`]*))?\}|([A-Za-z_][A-Za-z0-9_]*))")
#: A reference to ``PWD`` or ``OLDPWD`` (``$PWD``, ``${PWD%/*}``, ``${#PWD}``).
_PWD_REF_RE = _LazyRe(r"\$\{?#?(?:OLD)?PWD(?!\w)")
#: A literal path inside any ${v<op>word} expansion, nested ones included.
_EXPANSION_LITERAL_RE = _LazyRe(r"(?<=[-=+?])((?:/|~/|\.\./|\./)[^}$`\s\"']*)")


def _line_ends(stripped: str) -> tuple[int, ...]:
    """The offsets of the newlines in ``stripped`` outside its quotes
    (:func:`ctx.shsplit.blank_quoted`), or of every newline where it does
    not blank (a here-document)."""
    from ctx.shsplit import blank_quoted

    plain = blank_quoted(stripped)
    text = stripped if plain is None else plain
    return tuple(k for k, c in enumerate(text) if c == "\n")


def _shell_context_start(stripped: str, cwd: str | None, outer: dict[str, Any] | None,
                         spans: list[tuple[str, int, int]] | None = None,
                         fed: frozenset[int] = frozenset()) -> dict[str, Any]:
    """What the command text says before its first part runs: the literal
    ``for NAME in WORDS`` headers with their positions (a use sees the
    binding in effect where it stands), whether the command holds a
    substitution (its result reaches the parts as ``_``), and where the
    shell is (:func:`_dir_layout`).

    ``outer`` is the context of the shell that runs this command as a
    script (``bash -c``): the script starts where that shell is, or lost
    where that shell is lost. ``spans`` are the command's parts as
    :func:`ctx.shsplit.split_spans` gives them, and ``fed`` the indices of
    those whose own here-document or here-string is the script they run
    (:func:`_runs_unseen`)."""
    o = outer or {}
    here = o.get("cwd") or cwd
    ctx: dict[str, Any] = {
        "vars": dict(o.get("vars") or {}), "fors": dict(o.get("fors") or {}),
        "for_headers": [],
        # The directory relative paths are judged from (physical,
        # _physical_path), the one a `cd` resolves its operand from and
        # `$PWD` holds (logical), and whether the hook can no longer name it
        # (_dir_layout).
        "cwd": _physical_path(None, here) if here else here,
        "cwd_log": o.get("cwd_log") or here,
        "cwd_lost": bool(o.get("cwd_lost")) or bool(o.get("dir_gone"))
        or bool(here and _physical_path(None, here) is None),
        # A part ran text ctx does not see (_DIR_LOST_PROGS): no later cd
        # brings the directory back (_shell_context_step).
        "dir_gone": bool(o.get("dir_gone")),
        # Something on the line may change PWD itself: `$PWD` and `~+` stand
        # for no directory the hook can name (_pwd_may_change).
        "pwd_moves": bool(o.get("pwd_moves")) or _pwd_may_change(stripped, spans),
        # The line names a file ctx's root walk reads, or may change files
        # before ctx starts (_ctx_run_dir).
        "marks": bool(o.get("marks")) or _mentions_root_marker(stripped)
        or (spans is not None and _may_touch_files(stripped, spans)),
        # A cd in this `&&` list may not have run: the list's end loses the directory.
        "pending": False,
        "subst": bool(o.get("subst")) or "$(" in stripped or "`" in stripped,
        "parts": (), "fed": fed, "scopes": (),
        # Where the command's lines end, outside quotes: an alias defined
        # before one is used by the lines after it (_alias_reads).
        "newlines": _line_ends(stripped) if "alias" in stripped else (),
        # The parts that run a shell, which runs the file BASH_ENV or ENV
        # names (_startup_assigned).
        "shells": _shell_parts(spans) if spans and "ENV" in stripped else ()}
    if "pwd_outer" in o:
        ctx["pwd_outer"] = o["pwd_outer"]  # a script: _pwd_value
    if spans:
        layout = _dir_layout(stripped, spans, fed)
        if layout is None:
            ctx["cwd_lost"] = True
        else:
            ctx["parts"] = layout
        if fed:
            _script_moves(ctx, stripped, spans, fed)
    for m in _FOR_RE.finditer(stripped):
        try:
            words = shlex.split(m.group(2))
        except ValueError:
            words = None
        if words is not None and any("`" in w or "$(" in w for w in words):
            words = None
        ctx["for_headers"].append((m.start(), m.group(1), words))
    ctx["key"] = _ctx_key(ctx)
    return ctx


def _ctx_key(ctx: dict[str, Any]) -> str:
    return repr((sorted(ctx["vars"].items()), sorted((k, tuple(v) if v else v)
                                                     for k, v in ctx["fors"].items()),
                 ctx.get("cwd"), ctx.get("cwd_log"), ctx.get("cwd_lost"),
                 ctx.get("pwd_outer"), ctx.get("pwd_moves"), ctx.get("dir_gone")))


#: What ``$PWD`` and ``$OLDPWD`` stand for where the hook cannot name the
#: directory: a path that holds it is read from a place the hook does not
#: know, and the Read rule asks about it as outside (:func:`_pwd_value`).
_UNPLACED = "\0unplaced"


def _pwd_value(ctx: dict[str, Any]) -> str:
    """What ``$PWD`` holds where ``ctx`` stands: the directory the hook
    followed (logical, as the shell keeps it; a path made from it is
    resolved by :func:`_physical_path`), or :data:`_UNPLACED` where the
    directory is lost or not known, where something on the line may change
    PWD itself (:func:`_pwd_may_change`), and in a ``bash -c`` script whose
    ``$PWD`` the shell that runs it may expand instead (inside double
    quotes) in another directory (``env -C sub bash -c "cat $PWD/x"``, or a
    cd earlier in the script)."""
    here = None if ctx.get("cwd_lost") else (ctx.get("cwd_log") or ctx.get("cwd"))
    if not here or ctx.get("pwd_moves") or ("pwd_outer" in ctx and ctx["pwd_outer"] != here):
        return _UNPLACED
    return here


#: Builtins that may set a variable named by an argument (``unset "$X$Y"``,
#: ``export "$N=.."``, ``printf -v "$N"``, ``read "$N"``, ``wait -p "$N"``),
#: or, through an option, make a later plain assignment write another name
#: (``declare -n r``, then ``r=..``; ``declare -i``): see _pwd_may_change.
_VAR_WRITERS = frozenset({"unset", "export", "declare", "typeset", "readonly", "local",
                          "read", "printf", "mapfile", "readarray", "getopts", "wait"})
#: ``PWD`` as a word, anywhere (``$OLDPWD`` is not one).
_PWD_WORD_RE = _LazyRe(r"(?<!\w)PWD(?!\w)")
#: Arithmetic a flat list may hold outside ``let``, which can assign any
#: name, ``PWD`` too, also through a variable's value (``Y=PWD=0;
#: : $[Y]``): ``$[...]`` and an array subscript (``a[$N=0]=1``).
_ARITH_RE = _LazyRe(r"\$\[|\w\[")
#: ``IFS`` as a word: a line that may set it may split an unquoted ``$PWD``.
_IFS_WORD_RE = _LazyRe(r"(?<!\w)IFS(?!\w)")
#: What makes an argument other than a literal word: an expansion, a glob,
#: a brace, a backslash.
_NOT_LITERAL_CHARS = frozenset("$`*?[{\\")


def _pwd_may_change(text: str, spans: list[tuple[str, int, int]] | None) -> bool:
    """Whether anything on the line may change ``PWD`` other than a ``cd``
    the hook follows; then ``$PWD`` and ``~+`` stand for no directory the
    hook can name (:func:`_pwd_value`) on the whole line. Over-broad on
    purpose: such a line is asked about, not followed. True when

    * ``PWD`` is named anywhere but as a plain ``$PWD`` or ``${PWD}``, as
      written or with quotes and backslashes taken out (``PWD=..``,
      ``export PWD``, ``unset P''WD``, ``{PWD,X}``, even ``echo PWD``);
    * the line is not a flat list (:data:`_NOT_FLAT_RE`: any ``${...}``
      other than a plain ``${NAME}``, so ``${!X}``, ``${PWD:-..}`` and
      ``${X:$N=0}``; ``$((...))``, ``[[...]]``, a subshell, a group, a
      loop), read with its quoted text blanked (:func:`ctx.shsplit.blank_quoted`):
      the hook reads names only in a flat list;
    * it names ``IFS``, which may split an unquoted ``$PWD`` into words;
    * it holds arithmetic (:data:`_ARITH_RE`, or a part that holds the
      word ``let``), which can assign any name;
    * a part holds one of :data:`_VAR_WRITERS` as a word, wherever it
      stands (after a redirection, ``command --``, ``builtin``, ``time
      -p``), and an option or a word that is not literal: the name written
      is made at run time (``unset "$X$Y"``), or a later assignment writes
      another name (``declare -n r``)."""
    from ctx.shsplit import blank_quoted

    text = _shell_text(text)
    plain = blank_quoted(text)
    if (_NOT_FLAT_RE.search(_PLAIN_BRACE_VAR_RE.sub("$v", text if plain is None else plain))
            or _ARITH_RE.search(text) or _IFS_WORD_RE.search(text)):
        return True
    for t in (text, re.sub(r"[\"'\\]", "", text)):
        for m in _PWD_WORD_RE.finditer(t):
            a, b = m.start(), m.end()
            if t[a - 1:a] == "$" or (t[a - 2:a] == "${" and t[b:b + 1] == "}"):
                continue
            return True
    for seg, _start, _end in spans or [(text, 0, len(text))]:
        try:
            words = shlex.split(_shell_text(seg))
        except ValueError:
            return True
        if "let" in words or (any(w in _VAR_WRITERS for w in words) and any(
                w[:1] in ("-", "+") or _NOT_LITERAL_CHARS & set(w) for w in words)):
            return True
    return False


#: What the flat model of the directory does not follow (A-HOOK-10): a
#: backtick, any parenthesis or brace (subshells, substitutions, groups,
#: ``${...}`` with an operator, process substitution; a plain ``${NAME}``
#: is taken out first), a here-document or here-string, an
#: ANSI-C or locale string (``$'...'`` can spell any word), a lone ``&`` (a
#: background job; also ``&>``, which dash reads as one), a comment, the
#: words that open or close a compound command, and whitespace other than
#: space, tab and newline (the shell does not split on a carriage return, a
#: vertical tab, a form feed or a no-break space, where the hook's splitter
#: does: ``\vcd sub`` runs no cd). Searched in the text with its quoted
#: literal text blanked (:func:`ctx.shsplit.blank_quoted`): ``grep -n "for"
#: f`` and ``awk '{print $1}' f`` are flat lists, and ``"$(cd ..)"`` is not.
_NOT_FLAT_RE = _LazyRe(
    r"[`(){}]|<<|\$['\"]|(?<![&|<>])&(?!&)|(?:^|(?<=[\s;&|<>]))#|[^\S \t\n]"
    r"|(?<![\w./-])(?:if|fi|while|until|for|case|esac|select|function|coproc|done)(?![\w./-])"
    r"|(?<![^\s;&|])\[\[")
#: ``${NAME}``: a plain expansion, which moves nothing (not :data:`_NOT_FLAT_RE`).
_PLAIN_BRACE_VAR_RE = _LazyRe(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")
#: A word that changes the shell's directory, or a name ``cd`` reads
#: (a shell started with ``PWD`` naming its directory through a link takes
#: it: ``PWD=/x/link bash -c 'cd ..'`` goes to /x), or ``BASH_ENV``, the
#: script bash runs before a ``bash -c`` one. ``$PWD`` only reads it.
_DIR_WORD_RE = _LazyRe(r"(?<![\w./-])(?:cd|pushd|popd)(?![\w./-])")
_DIR_NAME_RE = _LazyRe(
    r"(?<![\w$])(?:OLDPWD|CDPATH|HOME|BASH_ENV)(?!\w)|(?<![\w${])PWD(?!\w)")
#: ``chdir`` is dash's and zsh's other name for ``cd`` (bash has none): it
#: loses the directory, as ``pushd`` does (:func:`_cd_operand` follows only
#: ``cd``). In a flat list it counts only as the word a part runs
#: (:func:`_command_word`; ``grep -c chdir f`` moves nothing); in anything
#: else, as any word.
_CHDIR_RE = _LazyRe(r"(?<![\w./-])chdir(?![\w./-])")
#: Programs that run text the hook does not see as parts (a script, a
#: string, a trap, ``mapfile -C``'s callback), or change what a later word
#: runs (an alias, ``enable -n cd``): at command position, the directory is
#: lost for the parts after it in a flat list, and for the whole of any other
#: line (:func:`_dir_layout`).
_DIR_LOST_PROGS = frozenset({"eval", "source", ".", "alias", "trap", "enable",
                             "mapfile", "readarray"})
def _runs_unseen(text: str, word: str | None, fed: bool = False) -> bool:
    """Whether the part ``text``, whose command word is ``word``, is one of
    :data:`_DIR_LOST_PROGS`: ``mapfile`` and ``readarray`` only with a
    callback (``-C``, also in a cluster) or a word that is not literal,
    which may be one; without them they run nothing (``mapfile -t L <
    a.txt``). ``source`` and ``.`` of their own here-document (``fed``:
    ``. /dev/stdin <<EOF``) run the parts the hook splits after them."""
    if word not in _DIR_LOST_PROGS or (fed and word in ("source", ".")):
        return False
    if word not in ("mapfile", "readarray"):
        return True
    words = _shell_words(text)
    if words is None:
        return True
    args = _split_redirects(words)[0]
    for a in args[args.index(word) + 1:] if word in args else args:
        if _NOT_LITERAL_CHARS & set(a) or (a.startswith("-") and "C" in a):
            return True
    return False


#: The joiners of a flat list (:func:`_dir_layout`).
_JOINER_RE = _LazyRe(r"&&|\|\||\|&|\||;|\n")
#: ``!`` or bash's ``time`` before a part (the splitter takes them off it).
_BANG_TIME_RE = _LazyRe(r"(?<![\w./-])(?:!|time)(?![\w./-])")


#: The only characters the shell splits words on (str.strip takes more).
_SH_BLANKS = " \t\n"


def _shell_text(text: str) -> str:
    """``text`` without line continuations, as the shell reads it."""
    return text.replace("\\\n", "")


def _mentions_dir(text: str, chdir: bool = True) -> bool:
    """Whether ``text`` names ``cd``, ``pushd``, ``popd``, ``OLDPWD``,
    ``CDPATH``, ``HOME``, ``BASH_ENV`` or (with ``chdir``) ``chdir`` as a
    word, as written or with its quotes and backslashes taken out (``c''d``
    is ``cd``)."""
    text = _shell_text(text)
    for t in (text, re.sub(r"[\"'\\]", "", text)):
        if _DIR_WORD_RE.search(t) or _DIR_NAME_RE.search(t) or (chdir and _CHDIR_RE.search(t)):
            return True
    return False


#: Command words that change the shell's directory (a ``cd`` the hook
#: follows or not, :func:`_dir_step`).
_DIR_PROGS = frozenset({"cd", "pushd", "popd", "chdir"})
#: Builtins whose arguments name the variables they set, where a quoted
#: argument still names one (``export "CDPATH=/x"``), and arithmetic,
#: which may assign through quoted text (``let "CDPATH=1"``).
_NAME_WRITERS = _VAR_WRITERS | {"let"}


def _part_moves(text: str, word: str | None, raw: bool = False) -> bool:
    """Whether the part ``text``, whose command word is ``word``
    (:func:`_command_word`), may change the directory or what a later
    ``cd`` reads: its word is ``cd``, ``pushd``, ``popd`` or ``chdir``, or
    it names a directory word or a name ``cd`` reads (:func:`_mentions_dir`)
    outside its quotes. Quoted text names a variable only as an argument of
    a builtin that sets the variables it names (:data:`_NAME_WRITERS`), or
    in ``[[ ]]`` arithmetic (``raw``, for a line that holds ``[[``): there
    the quotes count as written, and so does a name made at run time or
    spelled in ``$'...'`` (:func:`_writes_unnamed`). Elsewhere quoted text
    is plain text to the program (``grep -n "cd" f``, ``echo "HOME"``).
    ``read``, ``mapfile`` and ``readarray`` set only the names they are
    given (:func:`_read_builtin_names`): ``read -r v < "$HOME/.ver"`` sets
    v, not HOME."""
    if word in _DIR_PROGS:
        return True
    if word in _READ_BUILTIN_VALUED and not raw:
        names = _read_builtin_names(text, word)
        return names is None or any(
            _NOT_LITERAL_CHARS & set(n) or _DIR_NAME_RE.fullmatch(n) for n in names)
    if raw or (word in _NAME_WRITERS and _sets_names(text, word)):
        return (_mentions_dir(_PLAIN_BRACE_VAR_RE.sub("$v", text), chdir=False)
                or _writes_unnamed(text, word))
    from ctx.shsplit import blank_quoted

    plain = blank_quoted(_shell_text(text))
    return _mentions_dir(_PLAIN_BRACE_VAR_RE.sub("$v", text if plain is None else plain),
                         chdir=False)


def _sets_names(text: str, word: str | None) -> bool:
    """Whether the part ``text`` of :data:`_NAME_WRITERS` sets a variable:
    ``printf`` only with ``-v``, ``wait`` only with ``-p``, any other
    always."""
    if word not in ("printf", "wait"):
        return True
    try:
        words = shlex.split(_shell_text(text))
    except ValueError:
        return True
    flag = "-v" if word == "printf" else "-p"
    return any(w.startswith(flag) for w in words)


#: The options of ``read``, ``mapfile`` and ``readarray`` that take a
#: value: a prompt, a delimiter, a count, a time, a descriptor, a
#: callback (``read -a`` takes the name of the array it sets).
_READ_BUILTIN_VALUED = {"read": frozenset("adinNptu"), "mapfile": frozenset("dnOsuCc"),
                        "readarray": frozenset("dnOsuCc")}


def _read_builtin_names(text: str, word: str) -> list[str] | None:
    """The words of the part ``text`` (``read``, ``mapfile`` or
    ``readarray`` as ``word``) that name the variables it sets, quotes
    taken out. Not a redirection or its target, a here-string's word
    included (``read -r x < "$f"``), nor the value of an option
    (``read -p "go? " x``, ``mapfile -d "$D" L``); ``read -a``'s array
    name is one. An option cluster with a character that is not a letter
    (``read -$o x``) may spell any option, so it is returned as a name.
    None when the part does not split."""
    words = _shell_words(text)
    if words is None:
        return None
    args = _split_redirects(words)[0]
    if word in args:
        args = args[args.index(word) + 1:]
    valued = _READ_BUILTIN_VALUED[word]
    names: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            return names + args[i:]
        if not a.startswith("-") or a == "-":
            return names + args[i - 1:]
        for j in range(1, len(a)):
            if a[j] in valued:
                value = a[j + 1:]
                if not value and i < len(args):
                    value = args[i]  # `-d ''`, `-p "go? "`: the next word
                    i += 1
                if word == "read" and a[j] == "a":
                    names.append(value)
                break
            if not a[j].isalpha():
                names.append(a)
                break
    return names


def _writes_unnamed(text: str, word: str | None) -> bool:
    """Whether the part ``text`` (a builtin of :data:`_NAME_WRITERS` as
    ``word``) may set a variable whose name the text does not spell: a
    ``$'...'`` or ``$"..."`` string, a name made at run time (``export
    C${X}DPATH=/x``, ``read "$N"``, ``printf -v "$N"``) or a name reference
    (``declare -n``). For ``read``, ``mapfile`` and ``readarray`` only the
    words that name variables count (:func:`_read_builtin_names`): ``read
    -r x < "$f"`` sets x."""
    if word in _READ_BUILTIN_VALUED:
        names = _read_builtin_names(text, word)
        return names is None or any(_NOT_LITERAL_CHARS & set(n) for n in names)
    if "$'" in text or '$"' in text:
        return True
    try:
        words = shlex.split(_shell_text(text))
    except ValueError:
        return True
    if word in words:
        words = words[words.index(word) + 1:]
    for k, w in enumerate(words):
        if w.startswith(("-", "+")) and w not in ("-", "--"):
            if word in ("export", "declare", "typeset", "readonly", "local") and "n" in w:
                return True
            if word in ("printf", "wait") and w in ("-v", "-p") and k + 1 < len(words) and (
                    _NOT_LITERAL_CHARS & set(words[k + 1])):
                return True
            continue
        if word in ("printf", "wait", "let"):
            continue
        if _NOT_LITERAL_CHARS & set(w.partition("=")[0]):
            return True
    return False


def _command_word(text: str) -> str | None:
    """The word a part runs, past ``NAME=VALUE`` words, redirections (and
    the word each one takes, as the shell reads them: ``>/dev/null eval
    ...``, ``2> f cd ..``, ``<& 0 source s.sh``, ``{fd}<f . s.sh``,
    ``source<f s.sh``), ``!``, and ``command``, ``builtin`` or ``time``
    with their options; None when it is made at run time (``$X``, a
    substitution), starts with ``-`` (no program the line names: an
    option of something the hook took off, such as ``time -p``), or the
    part does not split."""
    words = _shell_words(text)
    if words is None:
        return None
    i = 0
    while i < len(words):
        redir = _redirect_at(words, i)
        if redir:
            # The target is the next word (_shell_words puts it there).
            i += 1 if redir.group(3) else 2
        elif _ENV_ASSIGN_RE.match(words[i]) or words[i] == "!":
            i += 1
        elif words[i] in ("command", "builtin", "time"):
            i += 1
            while i < len(words) and words[i].startswith("-") and words[i] != "-":
                i += 1
        else:
            break
    word = words[i] if i < len(words) else ""
    if "$" in word and _shell_word(word):
        return "sh"  # `$SHELL -c '...'`: a shell, which cannot move this one
    return None if "$" in word or "`" in word or word.startswith("-") else word


def _sets_restricted(seg: str) -> bool:
    """Whether a ``set`` part may turn on bash's restricted mode (``set
    -r``, also in a cluster such as ``-er``), where every later cd fails."""
    try:
        words = shlex.split(_shell_text(seg))
    except ValueError:
        return True
    for w in words[words.index("set") + 1:] if "set" in words else ():
        if w == "--" or not w.startswith("-"):
            return False
        if "r" in w[1:]:
            return True
    return False


def _dir_layout(stripped: str, spans: list[tuple[str, int, int]],
                fed: frozenset[int] = frozenset(),
                ) -> tuple[tuple[str, int, int, str | None, bool, bool, tuple | None, tuple],
                           ...] | None:
    """How each part of ``stripped`` runs, for the directory: ``(text,
    start, end, joiner, unsure, piped, steps, holes)`` per part, or None
    when the directory is lost for the whole line.

    The hook follows the directory through a flat list: simple commands
    joined by ``;``, ``&&``, ``||``, ``|``, ``|&`` or a newline. A line
    that is not one (:data:`_NOT_FLAT_RE`, searched with its quoted text
    blanked) is followed through the structure :func:`_scoped_layout`
    reads, where it can: subshells, groups, substitutions and loops. The
    whole line is lost when a part runs a word made at run time, and when
    the line names a directory word (:func:`_mentions_dir`) or runs one of
    :data:`_DIR_LOST_PROGS` and the hook cannot read its structure, or
    holds ``exec`` at command position or a ``set -r`` that makes every
    later cd fail. In a list, one of :data:`_DIR_LOST_PROGS` loses the
    directory for the parts after it (:func:`_shell_context_step`): the
    shell opens its own redirections before it runs (``mapfile -t L <
    a.txt``). ``joiner`` is the one before the part (None for the first),
    read from the text between the part and the one before it, where the
    parts' offsets put them; ``unsure`` says ``!`` or ``time`` stands in
    front of it; ``piped`` that a pipe joins it to a neighbour; ``steps``
    are the scopes the part enters and leaves before it runs (None in a
    flat list, :func:`_scope_steps`); ``holes`` the substitutions inside
    it, which are parts of their own (:func:`_own_text`). Empty for a line
    whose structure the hook cannot read that names no directory word and
    none of those programs: nothing in it moves the shell."""
    from ctx.shsplit import blank_quoted

    words = [_command_word(stripped[start:end]) for _seg, start, end in spans]
    if any(w is None for w in words):
        return None
    plain = blank_quoted(stripped)
    flat = _PLAIN_BRACE_VAR_RE.sub("$v", stripped if plain is None else plain)
    exec_or_r = "exec" in words or any(
        w == "set" and _sets_restricted(seg) for w, (seg, _s, _e) in zip(words, spans))
    if _NOT_FLAT_RE.search(flat) or exec_or_r:
        scoped = None if plain is None or exec_or_r else _scoped_layout(
            stripped, plain, spans, words, fed)
        if scoped is not None:
            return scoped
        return None if (_mentions_dir(_data_bodies_blanked(stripped)) or any(
            _runs_unseen(seg, w, k in fed) for k, (w, (seg, _s, _e))
            in enumerate(zip(words, spans)))) else ()
    out: list[tuple[str, int, int, str | None, bool, bool, tuple | None, tuple]] = []
    prev_end = 0
    for k, (seg, start, end) in enumerate(spans):
        gap = _shell_text(stripped[prev_end:start])  # `cd sub\<newline> | ...`
        m = _JOINER_RE.search(gap)
        joiner = m.group() if m else None
        if k and joiner is None:
            return None  # two parts with nothing between them: not a flat list
        unsure = bool(_BANG_TIME_RE.search(gap[m.end():] if m else gap))
        out.append((seg, start, end, joiner, unsure, joiner in ("|", "|&"), None, ()))
        prev_end = end
    for k in range(len(out) - 1):
        if out[k + 1][5]:
            out[k] = (*out[k][:5], True, None, ())
    return tuple(out)


def _data_bodies_blanked(stripped: str) -> str:
    """``stripped`` with the text of each here-document body that no shell
    reads as its script blanked, newlines kept, but for each expansion the
    shell makes in it (``cat > f <<'EOF'`` or ``bash -c 'cat > f' <<EOF``
    with ``cd ..`` in the body; ``${CDPATH:=..}`` or ``$(cd ..)`` there
    stays): the shell runs none of that text, so a directory word in it
    moves nothing. ``stripped`` as it is when the hook cannot split it."""
    from ctx.shsplit import split_spans

    if "<<" not in stripped:
        return stripped
    ranges: list[tuple[int, int]] = []
    if split_spans(stripped, data_bodies=ranges) is None or not ranges:
        return stripped
    chars = list(stripped)
    for a, b in ranges:
        for k in range(a, b):
            if chars[k] != "\n":
                chars[k] = " "
    return "".join(chars)


#: What a scope saves of the context where it opens (:func:`_scoped_layout`).
_SCOPE_KEYS = ("cwd", "cwd_log", "cwd_lost", "pending", "dir_gone", "vars")


def _scoped_layout(stripped: str, plain: str, spans: list[tuple[str, int, int]],
                   words: list[str | None], fed: frozenset[int],
                   ) -> tuple[tuple[str, int, int, str | None, bool, bool, tuple, tuple],
                              ...] | None:
    """The layout of a line that is not a flat list but whose structure
    the hook reads (:func:`ctx.shsplit.shell_tree` on ``plain``, the line
    with its quoted text blanked): one entry per part, as for a flat list,
    with the steps its context takes before the part runs. Each list is
    followed as a flat list is (a ``cd`` to a literal directory moves the
    parts after it in its own list); a substitution, subshell, group or
    compound command starts where the shell is when it runs, which for a
    substitution is just before the command it stands in; at its end the
    directory is back where it started, except after a group in which a
    part may move the shell, where it is lost (the group runs in the shell
    itself). A subshell or substitution also takes back the variables its
    parts set. None when the parts do not fall in the tree one for one, or
    a part of an ``if``, ``while``, ``until`` or ``for`` command (or its
    header) may move the shell outside a subshell or substitution: the
    caller then loses the directory for the whole line."""
    from ctx.shsplit import ShellNode, shell_tree

    tree = shell_tree(plain)
    if tree is None:
        return None
    slots: list[tuple[int, int, list[tuple[int, int]], str | None, bool, bool,
                      ShellNode | None, tuple]] = []
    ops: list[tuple] = []
    parent: dict[int, ShellNode | None] = {}
    nodes: dict[int, ShellNode] = {}

    def take() -> tuple:
        got = tuple(ops)
        ops.clear()
        return got

    def scope(node: ShellNode, level: ShellNode | None) -> None:
        parent[id(node)], nodes[id(node)] = level, node
        ops.append(("push",))
        if node.kind == "compound":
            for sub in node.substs:
                scope(sub, node)
        for items in node.lists:
            walk(items, node)
        ops.append(("pop", node))

    def walk(items: list[ShellNode], level: ShellNode | None) -> None:
        for k, item in enumerate(items):
            piped = item.joiner in ("|", "|&") or (
                k + 1 < len(items) and items[k + 1].joiner in ("|", "|&"))
            ops.append(("join", item.joiner))
            if item.kind == "cmd":
                for sub in item.substs:
                    scope(sub, level)
                slots.append((item.start, item.end, [(x.start, x.end) for x in item.substs],
                              item.joiner, item.bang, piped, level, take()))
                continue
            scope(item, level)
            for sub in item.tsubsts:
                scope(sub, level)
            if item.trailer is not None:
                slots.append((item.trailer[0], item.trailer[1],
                              [(x.start, x.end) for x in item.tsubsts], None, False, False,
                              level, take()))

    walk(tree, None)
    if len(slots) != len(spans):
        return None
    raw = "[[" in stripped
    moving: set[int] = set()
    out = []
    for k, ((seg, start, end), slot) in enumerate(zip(spans, slots)):
        a, b, holes, joiner, unsure, piped, level, steps = slot
        if not a <= start < b or any(x <= start < y for x, y in holes):
            return None
        text = _own_text(stripped, start, end, holes)
        if level is not None and (_part_moves(text, words[k], raw)
                                  or _runs_unseen(text, words[k], k in fed)):
            moving.add(id(level))
        out.append((seg, start, end, joiner, unsure, piped, steps, tuple(holes)))
    # A group or compound command in which a part may move the shell moves
    # the one around it (where that is a group or compound command too).
    for node in nodes.values():
        if node.header is not None and _mentions_dir(plain[node.header[0]:node.header[1]],
                                                     chdir=False):
            moving.add(id(node))
    changed = True
    while changed:
        changed = False
        for key in list(moving):
            here = nodes.get(key)
            up = parent.get(key)
            if here is None or here.kind not in ("group", "compound") or up is None:
                continue
            if up.kind in ("group", "compound") and id(up) not in moving:
                moving.add(id(up))
                changed = True
    if any(n.kind == "compound" and key in moving for key, n in nodes.items()):
        return None
    done = []
    for seg, start, end, joiner, unsure, piped, steps, own in out:
        fixed = []
        for op in steps:
            if op[0] == "pop":
                node = op[1]
                kind = ("lose" if id(node) in moving else "keep") if node.kind == "group" else (
                    "keep" if node.kind == "compound" else "sub")
                op = ("pop", kind)
            fixed.append(op)
        done.append((seg, start, end, joiner, unsure, piped, tuple(fixed), own))
    return tuple(done)


def _own_text(stripped: str, start: int, end: int, holes: tuple | list) -> str:
    """The text of the part at ``start``..``end`` of ``stripped`` with the
    inside of each substitution in it (``holes``, offsets in ``stripped``)
    blanked: those are parts of their own, which run in a subshell before
    it. The ``$(``, backtick or ``<(`` around each stays, so a word that
    holds one is still made at run time (``cd $(echo sub)``)."""
    text = stripped[start:end]
    for a, b in holes:
        if start <= a <= b <= end:
            text = text[0:a - start] + "_" * (b - a) + text[b - start:]
    return text


#: What a here-document script's start replaces in the line's context
#: while the walk is in that script (:func:`_script_dir_at`).
_SCRIPT_DIR_KEYS = ("cwd", "cwd_log", "cwd_lost", "pending", "pwd_outer", "script_lost")


def _script_moves(ctx: dict[str, Any], stripped: str, spans: list[tuple[str, int, int]],
                  fed: frozenset[int]) -> None:
    """Record in ``ctx`` the parts of ``stripped`` that make up the
    here-document or here-string script of a shell (``fed``), each with
    the part that runs it (``script_owners``), and for each such shell
    the directories its wrappers move it to and whether one of them runs
    it through a login shell (``script_moves``: ``env -C DIR``,
    ``--chdir``, ``sudo -D DIR``, ``run0 -D DIR``; ``sudo -i``). Read
    from the shell's part as written, so a directory made by a
    substitution is one the hook cannot name."""
    from ctx.shsplit import split_spans

    owners: list[int | None] = []
    body: list[bool] = []
    if split_spans(stripped, body, owners=owners) is None or len(owners) != len(spans):
        return
    script = {i: k for i, k in enumerate(owners) if k is not None and k in fed and not body[i]}
    if not script:
        return
    moves: dict[int, tuple[list[str], bool, bool]] = {}
    for k in set(script.values()):
        words = _shell_words(stripped[spans[k][1]:spans[k][2]])
        argv = _split_redirects(words)[0] if words is not None else []
        _inner, _elevated, moved, login = _unwrap_wrappers(argv)
        moves[k] = (moved, login, words is None)
    ctx["script_owners"], ctx["script_moves"] = script, moves


def _script_dir_at(new: dict[str, Any], index: int) -> None:
    """Place part ``index`` of a line with here-document scripts
    (:func:`_script_moves`). A part of the script of a shell behind a
    wrapper that moves it starts where that wrapper runs the shell (``env
    -C sub bash <<EOF`` with ``cat ../a.txt`` reads a.txt); lost where the
    hook cannot follow the move (``env -C "$X"``) or the shell runs behind
    a login shell, which reads a profile first (``sudo -i``), and then
    marked ``script_lost`` so its relative reads are asked about. The
    line's own directory comes back after the script. When part ``index``
    is such a shell, where its script starts is worked out from what the
    part itself sees."""
    owners = new["script_owners"]
    start = (new.get("script_at") or {}).get(owners.get(index, -1))
    if start is not None:
        if "line_dir" not in new:
            new["line_dir"] = {k: new[k] for k in _SCRIPT_DIR_KEYS if k in new}
        cwd, cwd_log, lost, pwd_outer, by_wrapper = start
        new.update(cwd=cwd, cwd_log=cwd_log, cwd_lost=lost, pending=False,
                   pwd_outer=pwd_outer, script_lost=by_wrapper)
    elif "line_dir" in new:
        for k in _SCRIPT_DIR_KEYS:
            new.pop(k, None)
        new.update(new.pop("line_dir"))
    moves = new["script_moves"].get(index)
    if moves is None:
        return
    moved, login, unread = moves
    here_lost = bool(new.get("cwd_lost"))
    if not (moved or login or unread):
        # Behind no move: the script starts where the shell runs, which
        # is the line's own directory unless the shell is itself in one.
        at = (new.get("cwd"), new.get("cwd_log"), here_lost, _pwd_value(new),
              bool(new.get("script_lost"))) if "line_dir" in new else None
    elif here_lost:
        at = (new.get("cwd"), new.get("cwd_log"), True, _pwd_value(new),
              bool(new.get("script_lost")))
    elif login or unread:
        at = (new.get("cwd"), new.get("cwd_log"), True, _pwd_value(new), True)
    else:
        found = _follow_dirs(new.get("cwd") or "", moved, new)
        at = (found or new.get("cwd"), found or new.get("cwd_log"), found is None,
              _pwd_value(new), found is None)
    new["script_at"] = {**(new.get("script_at") or {}), index: at}


def _shell_context_at(ctx: dict[str, Any], index: int, offset: int) -> dict[str, Any]:
    """The context part ``index`` (at ``offset`` in the command) sees: where
    the ``&&`` list a cd that may not have run ends, the directory is lost;
    each ``for`` variable is bound by the last header before the part; a
    part of a here-document script starts where its shell runs
    (:func:`_script_dir_at`)."""
    new = dict(ctx)
    if new.get("script_owners"):
        _script_dir_at(new, index)
    parts = ctx.get("parts") or ()
    steps = parts[index][6] if index < len(parts) else None
    if steps is not None:
        _scope_steps(new, steps)
    elif index < len(parts) and new.get("pending") and parts[index][3] in (";", "\n", "||"):
        new["cwd_lost"], new["pending"] = True, False
    fors = dict(ctx["fors"])
    binds = new["vars"]
    done = ctx.get("headers_done", 0)
    for k, (start, name, words) in enumerate(ctx.get("for_headers") or ()):
        if start < offset:
            if words is not None:
                expanded: list[str] | None = []
                for w in words:  # `for g in $f` with f literal before the loop
                    alts = _expand_word(w, new)
                    if alts is None:
                        expanded = None
                        break
                    expanded += alts
                words = expanded
            fors[name] = words
            if k >= done and name in binds:
                # `f=a.txt; for f in ../x; do ...`: the loop binds f again
                # after its assignment. f may hold any word of the list, or
                # (should the loop not run) what it held: each is judged.
                binds = {**binds, name: _joined(_binding_alts(binds[name]), words)}
            done = max(done, k + 1)
    new["fors"], new["vars"], new["headers_done"] = fors, binds, done
    new["at"] = offset
    new["key"] = _ctx_key(new)
    return new


def _scope_steps(new: dict[str, Any], steps: tuple) -> None:
    """Take the steps :func:`_scoped_layout` gives a part, in order:
    ``("join", joiner)`` ends a pending ``&&`` list at ``;``, a newline or
    ``||``, as in a flat list; ``("push",)`` opens a scope (the context is
    saved, and its own list has no pending ``cd``); ``("pop", kind)`` closes
    one: ``sub`` takes back the directory and the variables (a subshell or
    substitution), ``keep`` the directory (a group or compound command in
    which nothing moves the shell), and ``lose`` loses it."""
    for op in steps:
        if op[0] == "join":
            if new.get("pending") and op[1] in (";", "\n", "||"):
                new["cwd_lost"], new["pending"] = True, False
        elif op[0] == "push":
            new["scopes"] = (*(new.get("scopes") or ()),
                             tuple(new.get(k) for k in _SCOPE_KEYS))
            new["pending"] = False
        else:
            stack = new.get("scopes") or ()
            if not stack or op[1] == "lose":
                new["cwd_lost"], new["pending"] = True, False
            else:
                saved = dict(zip(_SCOPE_KEYS, stack[-1]))
                if op[1] != "sub":
                    del saved["vars"]
                new.update(saved)
            new["scopes"] = stack[:-1]


def _shell_dir(shctx: dict[str, Any] | None, cwd: str | None) -> str | None:
    """The directory a part runs in: the one followed, or ``cwd`` with no
    context; None where the directory is lost."""
    if shctx is None:
        return cwd
    return None if shctx.get("cwd_lost") else (shctx.get("cwd") or cwd)


def _cdpath_free(dest: str) -> bool:
    """Whether ``cd`` takes ``dest`` as it is, whatever CDPATH holds: an
    absolute name, or one that starts with ``.`` or ``..``."""
    return (os.path.isabs(dest) or dest in (".", "..")
            or dest.startswith(("./", "../")))


def _redirect_may_fail(words: list[str]) -> bool:
    """Whether a redirection on the part may fail, so the command does not
    run: any but one to ``/dev/null``, onto standard input, output or error
    (``2>&1``), or closing one (``>&-``). A descriptor above 2 may not be
    open (``cd sub >&5`` fails and stays where it was)."""
    i = 0
    while i < len(words):
        m = _redirect_at(words, i)
        if not m:
            i += 1
            continue
        op, rest = m.group(2), m.group(3)
        if not rest and i + 1 < len(words):
            target = words[i + 1]
            i += 2
        else:
            target = rest
            i += 1
        if target == "/dev/null" or (op in (">&", "<&") and target in ("0", "1", "2", "-")):
            continue
        return True
    return False


#: ``$PWD`` or ``${PWD}`` at the start of a ``cd`` operand, then nothing
#: or a literal path from ``/``: the directory the hook followed.
_PWD_OPERAND_RE = _LazyRe(r"\$(?:PWD|\{PWD\})(?=/|$)")


def _cd_operand(words: list[str]) -> tuple[str, str] | None:
    """The one literal operand of a part that is ``cd [--] DIR``, also
    behind ``NAME=VALUE`` words and ``command`` (none with an option), with
    one ``-P`` or ``-L`` before it, and that option's letter (``""`` for
    none). bash and dash both read them: ``-P`` goes to the directory with
    its links resolved, which ``$PWD`` then names; ``-L`` takes ``..``
    from the name as written, even under ``set -P`` or a ``SHELLOPTS``
    that holds ``physical``, which a plain ``cd`` in bash obeys. None for
    any other part: ``cd -``, ``cd`` alone, ``cd ~...``,
    another option, a second operand, a name made at run time or holding a
    glob or a brace, ``pushd``, ``popd``, ``builtin cd`` (dash has no
    ``builtin``: the cd does not run), a redirection that may fail, and a
    cd behind an assignment to OLDPWD, CDPATH, HOME or PWD (``CDPATH=/x cd
    sub`` goes to /x/sub) but an empty ``CDPATH=``. An operand that starts
    with ``$PWD`` or ``${PWD}`` (``cd "$PWD/sub"``) is kept as written:
    :func:`_dir_step` reads it as the directory the hook followed."""
    plain, _inputs = _split_redirects(words)
    if _redirect_may_fail(words):
        return None
    i = 0
    while i < len(plain) and (_ENV_ASSIGN_RE.match(plain[i]) or plain[i] == "command"):
        if _DIR_NAME_RE.match(plain[i]) and plain[i] != "CDPATH=":
            return None
        i += 1
    rest = plain[i:]
    if rest[:1] != ["cd"]:
        return None
    rest = rest[1:]
    mode = ""
    if rest[:1] in (["-P"], ["-L"]):
        mode, rest = rest[0][1], rest[1:]
    if rest[:1] == ["--"]:
        rest = rest[1:]
    if len(rest) != 1:
        return None
    dest = rest[0]
    pwd = _PWD_OPERAND_RE.match(dest)
    tail = dest[pwd.end():] if pwd else dest
    if not dest or dest[0] in "-~" or any(c in tail for c in "$`*?[{\\"):
        return None
    return dest, mode


def _shell_context_step(ctx: dict[str, Any], seg: str, index: int | None = None,
                        stripped: str = "") -> dict[str, Any]:
    """The context after part ``seg`` (part ``index`` of ``stripped``) ran:
    a literal assignment sets a variable (a substitution or anything not
    literal makes it unknown), ``read`` makes its names unknown, and a part
    that names a directory word moves the directory or loses it
    (:func:`_dir_step`)."""
    try:
        words = shlex.split(seg)
    except ValueError:
        words = None
    new = dict(ctx)
    if words:
        _step_vars(new, ctx, words)
    parts = ctx.get("parts") or ()
    if index is not None and index < len(parts):
        text = _own_text(stripped, parts[index][1], parts[index][2], parts[index][7])
        word = _command_word(text)
        if _runs_unseen(text, word, index in (ctx.get("fed") or ())):
            # It runs text ctx does not see (a script, a string, a trap, a
            # callback) or changes what a later word runs (an alias, `enable
            # -n cd`): the directory is lost for the rest of the line, a cd
            # to an absolute directory included.
            new["cwd_lost"], new["pending"], new["dir_gone"] = True, False, True
        elif _part_moves(text, word, "[[" in stripped):
            # Split as the shell reads it: `cd ..<f` goes to `..`.
            _dir_step(new, _shell_words(text), parts[index])
    new["key"] = _ctx_key(new)
    return new


#: Builtins that declare names (``export f=..``, ``local f=..``).
_DECL_BUILTINS = frozenset({"export", "local", "declare", "readonly", "typeset"})
#: POSIX special builtins: an assignment in front of one stays set after it
#: in dash and in bash's POSIX mode (``f=../x :``), and not in bash.
_SPECIAL_BUILTINS = frozenset({":", ".", "break", "continue", "eval", "exec", "exit",
                               "export", "readonly", "return", "set", "shift", "times",
                               "trap", "unset"})
#: ``NAME+=VALUE``: appended to what NAME holds.
_APPEND_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\+=")
#: A word that is a variable's name as it stands.
_NAME_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _step_vars(new: dict[str, Any], ctx: dict[str, Any], words: list[str]) -> None:
    """Set ``new["vars"]`` to the bindings after a part whose words (quotes
    taken out) are ``words`` ran, from ``ctx``'s. A part of only literal
    assignments (``f=a``), or ``export``/``local``/``declare``/``readonly``
    /``typeset`` with only assignments, sets them, unless a name is
    read-only on the line, where it keeps what it held as well. ``read``
    makes its names unknown. Where the name may hold the new value or the
    old one, both are kept (:func:`_joined`), so the hook never judges less
    than the earlier assignment alone: a ``+=`` (``f+=/x``), an assignment
    among other words of a declaring builtin (``export X f=..``), one in
    front of a special builtin (``f=.. :``, which dash keeps), ``printf
    -v`` with a format of ``%s`` alone, ``unset`` (``${f:-x}`` may then
    give x; ``unset "$N"`` may unset any name), and a loop header after
    the assignment (:func:`_shell_context_at`)."""
    old = ctx["vars"]
    binds = dict(old)
    ro = set(ctx.get("readonly") or ())

    def held(name: str) -> list[str] | None:
        if name in binds:
            return _binding_alts(binds[name])
        return list(ctx["fors"][name]) if ctx["fors"].get(name) else None

    def assign(word: str, sure: bool) -> None:
        m = _APPEND_ASSIGN_RE.match(word)
        if m:
            name, alts = m.group(1), _expand_word(word[m.end():], ctx)
            was = held(name)
            joined = None if was is None or alts is None else [
                ("" if w == _UNSET else w) + a for w in was for a in alts]
            binds[name] = _joined(was, joined)
            return
        name, _, value = word.partition("=")
        alts = _expand_word(value, ctx)
        if sure and name not in ro and "*" not in ro:
            binds[name] = _joined(None, alts)
        else:
            binds[name] = _joined(held(name), alts)

    lead = 0
    while lead < len(words) and (_ENV_ASSIGN_RE.match(words[lead])
                                 or _APPEND_ASSIGN_RE.match(words[lead])):
        lead += 1
    rest = words[lead:]
    if not rest or rest[0] in _SPECIAL_BUILTINS:
        for w in words[:lead]:
            assign(w, not rest)
    cmd = rest[0] if rest else ""
    args = rest[1:]
    if cmd in _DECL_BUILTINS:
        opts = [w for w in args if w.startswith(("-", "+"))]
        names = [w for w in args if not w.startswith(("-", "+"))]
        if cmd == "readonly" or any("r" in o for o in opts if o.startswith("-")):
            for w in names:
                n = w.partition("=")[0]
                ro.add(n if _NAME_WORD_RE.fullmatch(n) else "*")
        sure = not lead and bool(names) and all(_ENV_ASSIGN_RE.match(w) for w in names)
        for w in names:
            if _ENV_ASSIGN_RE.match(w) or _APPEND_ASSIGN_RE.match(w):
                assign(w, sure)
    elif cmd == "read" and not lead:
        for w in args:
            if not w.startswith("-"):
                binds[w] = None
    elif cmd == "unset":
        opts = [w for w in args if w.startswith("-")]
        if not any("f" in o for o in opts):
            for w in (w for w in args if not w.startswith("-")):
                targets = [w] if _NAME_WORD_RE.fullmatch(w) else [
                    *binds, *(k for k, v in ctx["fors"].items() if v)]
                for n in targets:
                    binds[n] = _joined(held(n), [_UNSET])
    elif cmd == "printf" and args and args[0].startswith("-v"):
        name = args[0][2:] or (args[1] if len(args) > 1 else "")
        fmt = args[1:] if args[0][2:] else args[2:]
        if fmt[:1] == ["--"]:
            fmt = fmt[1:]
        if _NAME_WORD_RE.fullmatch(name):
            binds[name] = _joined(held(name), _printf_value(fmt, ctx))
    if binds != old:
        new["vars"] = binds
    if ro:
        new["readonly"] = frozenset(ro)


def _printf_value(args: list[str], ctx: dict[str, Any]) -> list[str] | None:
    """What ``printf -v NAME FORMAT ARGS...`` puts in NAME, when FORMAT is
    literal and holds no directive but ``%s`` (and ``%%``), and each ARG
    stands for one literal word, no more of them than ``%s``
    (``printf -v f '%s/%s' "$d" x``); None otherwise."""
    if not args or _NOT_LITERAL_CHARS & set(args[0]):
        return None
    pieces = args[0].split("%%")
    if any("%" in piece.replace("%s", "") for piece in pieces):
        return None
    slots = sum(piece.count("%s") for piece in pieces)
    if len(args) - 1 > slots:
        return None
    values: list[str] = []
    for a in args[1:]:
        alts = _expand_word(a, ctx)
        if alts is None or len(alts) != 1:
            return None
        values.append(alts[0])
    values += [""] * (slots - len(values))
    out: list[str] = []
    for piece in pieces:
        chunks = piece.split("%s")
        text = chunks[0]
        for chunk in chunks[1:]:
            text += values.pop(0) + chunk
        out.append(text)
    return ["%".join(out)]


def _dir_step(new: dict[str, Any], words: list[str] | None, part: tuple) -> None:
    """Move ``new`` past a part of a list that may move the shell
    (:func:`_part_moves`). A ``cd`` to one literal directory
    (:func:`_cd_operand`; ``$PWD`` there is the directory followed) moves it there
    when the part is not behind ``!`` or ``time``, not after ``||``, not in
    a pipeline, and the directory exists, is not reached through a symbolic
    link by ``..``, and is not a name CDPATH may redirect while CDPATH is
    set. A relative one needs a directory the hook can name; an absolute
    one ends a lost directory. After ``&&`` the cd may not have run: the
    parts of its ``&&`` list see where it went, and the list's end loses the
    directory (:func:`_shell_context_at`). Anything else loses it."""
    joiner, unsure, piped = part[3], part[4], part[5]
    got = (_cd_operand(words) if words is not None and not (unsure or piped or new.get("dir_gone"))
           else None)
    dest, mode = got if got is not None else (None, "")
    physical = mode == "P"
    pwd = _PWD_OPERAND_RE.match(dest) if dest is not None else None
    if pwd is not None and dest is not None:
        # `cd "$PWD/sub"`: the directory the hook followed, when it names
        # one that no word splitting or glob in the shell can change.
        base = _pwd_value(new)
        dest = None if base == _UNPLACED or set(base) & set(" \t\n*?[") else (
            base + dest[pwd.end():])
    lands: str | None = None
    if dest is not None and joiner != "||":
        here = new.get("cwd_log") or ""
        if physical and (os.path.isabs(dest) or not (
                new.get("cwd_lost") or not here
                or (not _cdpath_free(dest) and os.environ.get("CDPATH")))):
            # `cd -P DIR`: where the kernel opens it, links resolved; `$PWD`
            # names that directory after it.
            lands = _physical_path(here or "/", dest)
        elif physical:
            lands = None
        elif os.path.isabs(dest):
            lands = os.path.normpath(dest)
        elif (new.get("cwd_lost") or not here
              or (not _cdpath_free(dest) and os.environ.get("CDPATH"))):
            lands = None  # lost before, or a name an inherited CDPATH may redirect
        else:
            lands = os.path.normpath(os.path.join(here, dest))
        if lands is not None and not (os.path.isdir(lands) and os.access(lands, os.X_OK)):
            lands = None
        if lands is not None and mode == "L" and not _logical_dirs(here or "/", dest):
            lands = None  # bash falls back to the kernel's way, dash does not
        if lands is not None and not mode and ".." in dest.split("/") and (
                _physical_path(here or "/", dest) != _physical_path(None, lands)):
            # `..` through a symbolic link: a plain cd in bash goes the
            # physical way under `set -P` or an inherited SHELLOPTS, dash
            # the logical one. `-L` and `-P` say which.
            lands = None
    real = _physical_path(None, lands) if lands is not None else None
    if lands is None or real is None:
        new["cwd_lost"], new["pending"] = True, False
        return
    new["cwd_log"], new["cwd"], new["cwd_lost"] = lands, real, False
    new["pending"] = bool(new.get("pending")) or joiner == "&&"


def _logical_dirs(here: str, dest: str) -> bool:
    """Whether every name ``cd -L dest`` takes ``..`` from, read as
    written from ``here``, is a directory. bash checks them; where one is
    not, it changes to ``dest`` the kernel's way, through the links, while
    dash still takes the name as written."""
    path = dest if os.path.isabs(dest) else os.path.join(here, dest)
    at = os.sep
    for name in path.split(os.sep):
        if name in ("", "."):
            continue
        if name == "..":
            if not os.path.isdir(at):
                return False
            at = os.path.dirname(at) or os.sep
        else:
            at = os.path.join(at, name)
    return os.path.isdir(at)


_TILDE_DIR_RE = _LazyRe(r"~([+-]?)(\d*)(?=/|$)")


def _tilde_dir(word: str, ctx: dict[str, Any]) -> str:
    """``word`` with bash's directory tildes taken out: ``~+`` is ``$PWD``
    (:func:`_pwd_value`), and ``~-`` (``$OLDPWD``) and the directory stack's
    ``~N``, ``~+N``, ``~-N`` are :data:`_UNPLACED`. ``~`` and ``~user`` are
    left to :func:`_home_expand`."""
    m = _TILDE_DIR_RE.match(word)
    if not m or not (m.group(1) or m.group(2)):
        return word
    here = _pwd_value(ctx) if m.group(1) == "+" and not m.group(2) else _UNPLACED
    return here + word[m.end():]


def _home_expand(word: str) -> str:
    """``~`` and ``~/x`` against the account's home (never ``$HOME``);
    ``~user`` through the account database; :data:`_UNPLACED` for a user
    name the database cannot be asked about (a NUL, a lone surrogate)."""
    if word == "~" or word.startswith("~/"):
        home = _account_home()
        return home + word[1:] if home else word
    if word.startswith("~"):
        try:
            return os.path.expanduser(word)
        except ValueError:
            return _UNPLACED + word
    return word


#: A value a name may hold that is no value: the name may be unset there
#: (``unset f``), so ``${f:-x}`` may give x (:func:`_var_pick`).
_UNSET = "\0unset"
#: The most values the hook keeps for one name (:func:`_joined`).
_BINDING_ALTS_MAX = 64


def _binding_alts(value: str | tuple[str, ...] | list[str] | None) -> list[str] | None:
    """The values a binding of ``ctx["vars"]`` (or a ``for`` list) stands
    for: one value, a tuple of the values the name may hold, or None when
    it is made at run time."""
    if value is None:
        return None
    return [value] if isinstance(value, str) else list(value)


def _joined(old: list[str] | None, new: list[str] | None) -> str | tuple[str, ...] | None:
    """A binding for a name that may hold any of ``old`` (what it held) or
    ``new`` (what a builtin, a loop or ``unset`` may have put there): each
    is judged where the name is read, so the hook never judges less than
    the earlier assignment alone. A side made at run time (None) adds
    nothing; past :data:`_BINDING_ALTS_MAX` values, the binding is ``old``
    as it was."""
    alts = list(dict.fromkeys([*(old or ()), *(new or ())]))
    if len(alts) > _BINDING_ALTS_MAX:
        alts = list(old or ())
    if not alts:
        return None
    return alts[0] if len(alts) == 1 else tuple(alts)


def _var_pick(value: str, op: str | None, word: str | None) -> str:
    """What ``${NAME<op>word}`` (or ``$NAME`` with no ``op``) gives when
    NAME holds ``value`` (:data:`_UNSET`: not set)."""
    unset = value == _UNSET
    empty = unset or value == ""
    word = word or ""
    if op in (":-", ":="):
        return word if empty else value
    if op in ("-", "="):
        return word if unset else value
    if op == ":+":
        return "" if empty else word
    if op == "+":
        return "" if unset else word
    return "" if unset else value


def _expand_word(word: str, ctx: dict[str, Any] | None) -> list[str] | None:
    """The literal words ``word`` stands for: the command's own literal
    assignments and ``for`` lists (each value a name may hold there,
    :func:`_joined`), ``${v:-default}``/``${v:=default}`` defaults,
    ``$HOME`` (the account's home) and ``$PWD`` (the directory at that
    point, :func:`_pwd_value`; :data:`_UNPLACED` where the hook cannot name
    it, and for ``$OLDPWD``). None when anything in it is produced at run
    time (an unassigned or environment variable, a substitution or its
    ``_``)."""
    if "$" not in word and "`" not in word:
        if ctx is not None and ctx.get("subst") and "_" in word.split("/"):
            return None  # where a substitution's result stands
        return [word]
    if "`" in word or "$(" in word:
        return None
    ctx = ctx or {"vars": {}, "fors": {}}
    outs = [""]
    pos = 0
    for m in _VAR_REF_RE.finditer(word):
        name = m.group(1) or m.group(4)
        lit = word[pos:m.start()]
        if "$" in lit:
            return None
        op, word_ = m.group(2), m.group(3)
        if name in ("PWD", "OLDPWD"):
            # Set by every cd, so never from an assignment the hook saw. With
            # an operator (`${PWD:-..}`), PWD may have been unset or emptied
            # by a name made at run time: no directory the hook can name.
            choices = [_pwd_value(ctx) if name == "PWD" and op is None else _UNPLACED]
        elif name in ctx["vars"]:
            values = _binding_alts(ctx["vars"][name])
            if values is None:
                return None
            choices = list(dict.fromkeys(_var_pick(v, op, word_) for v in values))
        elif ctx["fors"].get(name):
            # `for f in a b; do cat "${f:-x}"; done`: f holds a word of the list.
            choices = list(dict.fromkeys(_var_pick(v, op, word_) for v in ctx["fors"][name]))
        elif op in (":-", "-", ":=", "="):
            choices = [word_]  # ${v:-default}: v has no literal value here
        elif op is not None:
            return None
        elif name == "HOME":
            home = _account_home()
            if not home:
                return None
            choices = [home]
        else:
            return None
        outs = [o + lit + c for o in outs for c in choices]
        if len(outs) > 64:
            return None
        pos = m.end()
    tail = word[pos:]
    if "$" in tail:
        return None
    return [o + tail for o in outs]


_GLOB_ENTRIES_MAX = 5000
_GLOB_CHARS_SET = frozenset("*?[")


def _glob_class(pattern: str, root: str | None, trusted: dict[str, Any] | None) -> str | None:
    """The Read-rule class of an absolute glob. Its literal directory part
    outside the workspace (and the host-handed directories) is outside, a
    secret directory is secret, whatever it matches. Inside, up to
    _GLOB_ENTRIES_MAX entries are enumerated: every name is checked against
    the secret list, only links are resolved (a regular file in a directory
    already inside is inside), and anything that is not a file or directory
    is not_file. Over the bound, or on an error: "skip" (not judged)."""
    parts = pattern.split("/")
    k = next(i for i, part in enumerate(parts) if _GLOB_CHARS_SET & set(part))
    lit_dir = "/".join(parts[:k]) or "/"
    cls = _read_path_class(lit_dir, root, trusted)
    if cls in ("secret", "outside"):
        return cls
    from ctx.pathglob import matches as _glob_matches

    top = _real_root(root) if root else None
    worst: str | None = None
    if k == len(parts) - 1:
        name_pat = parts[k]
        hidden_ok = name_pat.startswith(".")
        try:
            real_dir = os.path.realpath(lit_dir)
            # The directory's scoped forms once; each name is appended to them.
            pre_lit = _scoped_to(os.path.abspath(lit_dir), top)
            pre_real = _scoped_to(real_dir, top)
            pre_lit = "" if pre_lit == "." else pre_lit.rstrip("/") + "/"
            pre_real = "" if pre_real == "." else pre_real.rstrip("/") + "/"
            same_pre = pre_lit == pre_real
            match_all = name_pat == "*"
            with os.scandir(lit_dir) as it:
                for n, entry in enumerate(it):
                    if n >= _GLOB_ENTRIES_MAX:
                        # Past the bound: what was found so far still counts
                        # (a link out, a device); the rest is not judged.
                        return worst or "skip"
                    name = entry.name
                    if (name.startswith(".") and not hidden_ok) or \
                            (not match_all and not _glob_matches(name, name_pat)):
                        continue
                    lit = os.path.join(lit_dir, name)
                    if _SECRET_PATH_RE.search(pre_lit + name) or (
                            same_pre is False and _SECRET_PATH_RE.search(pre_real + name)):
                        return "secret"
                    if entry.is_symlink():
                        c = _read_path_class(lit, root, trusted)
                    elif entry.is_file(follow_symlinks=False) or entry.is_dir(follow_symlinks=False):
                        c = None
                    else:
                        c = "not_file"
                    if c and _READ_CLASS_RANK[c] > _READ_CLASS_RANK.get(worst or "", 0):
                        worst = c
                        if c == "secret":
                            return c
        except OSError:
            return "skip"
        return worst
    import glob as _glob
    from itertools import islice

    try:
        found = list(islice(_glob.iglob(pattern), _GLOB_ENTRIES_MAX + 1))
    except (OSError, ValueError, re.error):
        return "skip"
    for path in found[:_GLOB_ENTRIES_MAX]:
        c = _read_path_class(path, root, trusted)
        if c and _READ_CLASS_RANK[c] > _READ_CLASS_RANK.get(worst or "", 0):
            worst = c
    if len(found) > _GLOB_ENTRIES_MAX:
        return worst or "skip"
    return worst


#: ``lost``: read where the hook cannot name the directory (a relative path
#: after a directory change it does not follow, ``$PWD`` there, ``$OLDPWD``):
#: asked about like ``outside``, with its own reason (_LOST_DIR_READ_REASON).
_READ_CLASS_RANK = {"secret": 3, "not_file": 2, "outside": 2, "lost": 1}


_SHELLS = frozenset({"bash", "rbash", "sh", "zsh", "dash", "ksh", "mksh", "ash"})
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_SUBST_INPUT_RE = _LazyRe(r"\$\(\s*<\s*([^()\s;|&<>]+)\s*\)")


def _shell_restricted(argv: list[str]) -> bool:
    """Whether a shell runs restricted, where every cd fails: named
    ``rbash``, or with options before its script that turn the mode on
    (``bash -r -c``, ``bash -rc``)."""
    if argv and os.path.basename(argv[0]) == "rbash":
        return True
    for a in argv[1:]:
        if a == "--" or not a.startswith("-") or a.startswith("--"):
            return False
        if "r" in a[1:]:
            return True
    return False


_SHORT_C_CLUSTER_RE = _LazyRe(r"-[A-Za-z]*c[A-Za-z]*")


def _shell_runs_string(argv: list[str]) -> bool:
    """Whether a shell's words hold a short-option cluster with ``c`` (it
    runs a command string), wherever it stands among them."""
    return any(_SHORT_C_CLUSTER_RE.fullmatch(a) for a in argv[1:])


def _shell_script(argv: list[str]) -> str | None:
    """The script of ``bash -c``/``sh -ec``/``bash -lc`` (any short-option
    cluster holding ``c``), or None."""
    for i, a in enumerate(argv[1:], start=1):
        if a == "--" or not a.startswith("-") or a.startswith("--"):
            return None
        if "c" in a[1:]:
            rest = [x for x in argv[i + 1:]]
            while rest and rest[0].startswith("-") and rest[0] != "-":
                rest = rest[1:]
            return rest[0] if rest else None
    return None


#: find's options before its start points (GNU find): ``-H``, ``-L``,
#: ``-P`` alone or together, ``-D DEBUGOPTS`` and ``-Olevel``; ``--`` ends them.
_FIND_LEAD_FLAG_RE = re.compile(r"-[HLP]+|-O\d*")


def _find_exec_roots(argv: list[str]) -> tuple[list[str], list[str], list[str] | None] | None:
    """``(roots, operands, moved)`` for ``find ... -exec <reader> ...``: the
    starting points, the places it reads; the reader's own literal
    operands; and the directories a wrapper in front of the reader moves it
    to (:func:`_unwrap_for_read`), relative to where find runs, or None when
    that cannot be followed (a ``ctx run --cwd``/``--workspace`` in front).
    A start point find takes from a file (``-files0-from``) is returned as
    a word no expansion names, so the reads are judged where the hook
    cannot say. None when no reader is executed (behind ``ctx run`` too)."""
    roots: list[str] = []
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--":
            i += 1
            break
        if _FIND_LEAD_FLAG_RE.fullmatch(a):
            i += 1
        elif a == "-D":
            i += 2
        elif a.startswith("-D"):
            i += 1
        else:
            break
    # GNU find takes `,` as a start point too (`find , .. -exec ...` reads
    # under `..`); `(` and `!` begin the expression.
    while i < len(argv) and not argv[i].startswith("-") and argv[i] not in ("(", "!"):
        roots.append(argv[i])
        i += 1
    if any(a == "-files0-from" or a.startswith("-files0-from=") for a in argv):
        roots.append("$(-files0-from)")  # names arriving from a file
    for j, a in enumerate(argv):
        if a in _FIND_EXEC and j + 1 < len(argv):
            # The command ends at its terminator, which find does not pass
            # (`-exec ctx run --shell 'cat x' \;` runs the one string).
            cmd: list[str] = []
            for w in argv[j + 1:]:
                if w == ";" or (w == "+" and cmd and cmd[-1] == "{}"):
                    break
                cmd.append(w)
            inner, _el, moved_to = _unwrap_for_read(cmd)
            moved: list[str] | None = moved_to
            # Each `ctx run` taken off shortens the words, so this ends.
            for _nest in range(len(" ".join(inner)) + 1):
                run = _ctx_run_split(inner) if inner else None
                if run is None:
                    break
                # `-exec ctx run -- cat {} +`: ctx runs the reader where it
                # starts, unless --cwd or --workspace moves it there.
                if run[1] is not None or any(
                        _long_option(w, _CTX_RUN_VALUED)[0] == "cwd"
                        for w in run[0][2:_ctx_run_command_at(run[0]) or 2]):
                    moved = None
                inner, _el, more = _unwrap_for_read(_ctx_run_inner(run[0]))
                if moved is not None:
                    moved = moved + more
            if inner and os.path.basename(inner[0]) in _FILE_READERS:
                # The reader's own literal operands are read too
                # (`find . -exec cat /etc/x {} +`), up to the terminator,
                # from the directory a wrapper moves it to
                # (`-exec env -C / cat etc/passwd`).
                body: list[str] = []
                for w in inner:
                    if w in (";", "+"):
                        break
                    body.append(w)
                own = [o for o in _reader_operands(os.path.basename(inner[0]), body)
                       if "{}" not in o]
                return roots or ["."], own, moved
    return None


def _follow_dirs(start: str, dirs: list[str], ctx: dict[str, Any]) -> str | None:
    """Where a program runs after wrappers move it through ``dirs``
    (``env -C``, ``sudo -D``, ``ctx run --cwd``: each relative to the one
    before), starting at ``start``: each is a ``chdir``, so it is resolved
    as the kernel does (:func:`_physical_path`; ``env -C link/..`` goes to
    the directory above where ``link`` points). None when a directory is
    not one the hook can resolve (``env -C "$X"``, ``env -C "$(pwd)"``,
    ``env -C ~-``): where the program runs is then lost."""
    at = start
    for d in dirs:
        alts = _expand_word(d, ctx) if d else None
        dest = _home_expand(_tilde_dir(alts[0], ctx)) if alts and len(alts) == 1 else None
        if dest is None or _UNPLACED in dest:
            return None
        found = _physical_path(at, dest)
        if found is None:
            return None
        at = found
    return at


#: ``ctx run``'s options that take a value as the next word, by the
#: shortest prefix argparse takes for each (``--c`` is ``--compact`` or
#: ``--cwd``, ``--bg`` is a flag of its own).
_CTX_RUN_VALUED = {"cwd": "cw", "focus": "f", "timeout": "t", "bg-after": "bg-", "wire": "w"}
#: Its flags, the same way (``--s`` is ``--shell``, ``--bg`` the flag).
_CTX_RUN_FLAGS = {"shell": "s", "json": "j", "passthrough": "p", "bg": "bg",
                  "compact": "co", "help": "h"}
#: ctx's own options before the command (cli.py), the same way.
_CTX_GLOBAL_VALUED = {"workspace": "wo", "wire": "wi"}
_CTX_GLOBAL_FLAGS = {"compact": "c"}


def _long_option(word: str, table: dict[str, str]) -> tuple[str | None, bool, str]:
    """``(name, attached, value)`` for ``--NAME[=VALUE]`` when NAME is one of
    ``table``'s options or an abbreviation argparse takes (at least the
    prefix ``table`` gives), else ``(None, ...)``."""
    name, eq, value = word[2:].partition("=") if word.startswith("--") else ("", "", "")
    full = next((f for f, least in table.items()
                 if name and name.startswith(least) and f.startswith(name)), None)
    return full, bool(eq), value


def _ctx_run_split(argv: list[str]) -> tuple[list[str], str | None] | None:
    """``(["ctx", "run", ...], workspace)`` when ``argv`` runs ``ctx run``,
    with ctx's own options before ``run`` (``ctx --workspace W run -- ...``)
    taken out and the ``--workspace`` value given, if any; else None."""
    if not argv or os.path.basename(argv[0]) != "ctx":
        return None
    workspace: str | None = None
    i = 1
    while i < len(argv) and argv[i].startswith("--"):
        full, eq, value = _long_option(argv[i], _CTX_GLOBAL_VALUED)
        i += 1
        if full is None:
            if _long_option(argv[i - 1], _CTX_GLOBAL_FLAGS)[0] is None:
                return None
            continue
        if not eq:
            value = argv[i] if i < len(argv) else ""
            i += 1
        if full == "workspace":
            workspace = value
    if i >= len(argv) - 1 or argv[i] != "run":
        return None
    return [argv[0], *argv[i:]], workspace


#: The largest ``.git`` file ctx's root walk is followed through; a larger
#: one loses the directory rather than being read.
_GIT_FILE_MAX = 1 << 20
#: A name on the line that may make a root marker before ``ctx run`` starts
#: (quotes and backslashes taken out first): ``touch sub/ctx.toml``,
#: ``mkdir .git``, ``echo gitdir: x > .git``.
_ROOT_MARKER_RE = re.compile(r"ctx\.toml|\.git|gitdir")


def _mentions_root_marker(text: str) -> bool:
    """Whether ``text`` names a file ctx's root walk reads (``ctx.toml``,
    ``.git``), as written or with quotes and backslashes taken out."""
    return bool(_ROOT_MARKER_RE.search(text)
                or _ROOT_MARKER_RE.search(re.sub(r"[\'\"\\]", "", text)))


#: Parts that change no file: a line made only of these and one ``ctx
#: run`` leaves the root markers on disk as the hook reads them.
_NO_WRITE_PROGS = frozenset({"cd", "test", "[", "true", "false", ":", "pwd", "echo"})


def _may_touch_files(text: str, spans: list[tuple[str, int, int]] | None) -> bool:
    """Whether something on the line ``text`` (parts ``spans``) other than
    one ``ctx run`` may make, remove or change a file before ctx starts, so
    the root markers the hook reads on disk now may not be the ones ctx
    finds (``cd gd && rm .gi? && ctx run --cwd . -- cat ../x``): a second
    part that is not a ``cd`` or a test, a redirect that writes, or a
    substitution the shell runs first. True when the line does not split."""
    if spans is None:
        return True
    if any(c in text for c in (">", "$(", "`", "<(")):
        return True
    words = [_command_word(text[start:end]) for _seg, start, end in spans]
    return sum(w not in _NO_WRITE_PROGS for w in words) > 1


def _ctx_found_root(start: str) -> str | None:
    """The workspace root ``ctx run`` finds when it starts in ``start`` with
    no ``--workspace`` (``workspace.resolve_workspace``): the nearest
    directory from ``start`` up to ``/`` that holds a ``ctx.toml`` file or a
    ``.git`` marker ctx reads as one (``workspace._git_dir``: a directory,
    or a file whose UTF-8 text, stripped, starts with ``gitdir: ``; a file
    that does not decode, or says anything else, is not one). None where
    there is neither: ctx then asks ``git rev-parse``, whose answer a git
    directory's ``core.worktree`` can move anywhere, so the hook does not
    name it; None too for a ``.git`` file over _GIT_FILE_MAX bytes."""
    cur = start
    while True:
        if os.path.isfile(os.path.join(cur, "ctx.toml")):
            return cur
        marker = os.path.join(cur, ".git")
        if os.path.isdir(marker):
            return cur
        if os.path.isfile(marker):
            try:
                if os.path.getsize(marker) > _GIT_FILE_MAX:
                    return None
                with open(marker, encoding="utf-8") as fh:
                    text = fh.read()
            except (OSError, UnicodeDecodeError, ValueError):
                text = ""
            if text.strip().startswith("gitdir: "):
                return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def _ctx_run_dir(argv: list[str], workspace: str | None, start: str,
                 marks: bool, ctx: dict[str, Any]) -> str | None:
    """Where ``ctx run [flags] -- CMD`` (``argv``, as :func:`_ctx_run_split`
    gives it) runs CMD, from the shell's ``start`` directory: ``--cwd DIR``
    is resolved from the workspace root (ctx.commands.execute,
    ``Workspace.confine``), not from the shell's directory, so ``ctx run
    --cwd . -- head ../x`` reads the file beside the workspace whatever
    directory it is typed in. That root is the one ctx itself finds where
    it starts (:func:`_ctx_found_root`), not the session's: after ``cd ..``,
    ``ctx run --cwd .`` runs in the directory above the workspace. ctx's
    own ``--workspace W`` (resolved from ``start``) names that root instead,
    and without ``--cwd`` the command then runs at ``start`` when that is
    inside W, else at W. Without either, ``start``. None when a value cannot
    be resolved, when ctx's root depends on git (no marker on the way up),
    or when the line names a root marker or may change files before ctx
    starts (``marks``: ``touch ctx.toml`` or ``rm ctx.tom?`` before ``ctx
    run`` moves the root the hook reads on disk now)."""
    values: dict[str, str] = {}
    sep = _ctx_run_command_at(argv)
    if sep is None:
        return None
    i = 2
    while i < sep:
        full, eq, value = _long_option(argv[i], _CTX_RUN_VALUED)
        i += 1
        if full is None:
            continue
        if not eq:
            value = argv[i] if i < sep else ""
            i += 1
        values[full] = value
    if "cwd" not in values and workspace is None:
        return start
    if workspace is not None:
        root = _follow_dirs(start, [workspace], ctx)
    elif marks:
        return None
    else:
        root = _ctx_found_root(start)
    if root is None:
        return None
    root = _physical_path(None, root)  # ctx run compares real paths (_caller_cwd)
    if root is None:
        return None
    if "cwd" not in values:
        inside = start == root or start.startswith(root.rstrip(os.sep) + os.sep)
        return start if inside else root
    return _follow_dirs(root, [values["cwd"]], ctx)


def _read_rule_verdict(command: str, policy: dict[str, Any], cwd: str | None,
                       shctx: dict[str, Any] | None, _depth: int = 0) -> str | None:
    """The strictest Read-rule class over the files this command visibly
    reads, or None. Not judged (base's decision stands): a path produced at
    run time (a substitution, a variable set from a command or ``read``, an
    environment variable other than ``$HOME``, ``$PWD`` and ``$OLDPWD``,
    which :func:`_expand_word` gives), ``xargs`` (its names
    arrive on stdin), files interpreters and scripts open, a glob over more
    than _GLOB_ENTRIES_MAX entries. Where a wrapper's directory (``env
    -C``/``sudo -D``, ``ctx run --cwd``) cannot be followed (``env -C
    "$X"``, ``env -C ~-``), where the program runs is not known, and each
    relative path it reads is ``lost``: asked about with the reason that
    ctx cannot tell where it is (_LOST_DIR_READ_REASON). So
    is each one read where the shell's directory is lost (``cwd_lost``,
    :func:`_dir_layout`: ``cd "$X"``, ``cd -``, ``popd``, a cd in a
    subshell, a loop or a substitution, and the rest the flat list does not
    follow), each one a ``bash -c`` script reads when it starts there, and
    each path named through a directory the hook cannot name
    (:data:`_UNPLACED`: ``$PWD`` or ``~+`` there or where the line may
    change PWD, ``$OLDPWD``, ``~-``, ``${PWD%/*}``). A file redirected in
    (``tr a b < f``, ``read x < f``) and a ``$(< f)`` are judged whatever
    the program is: the shell opens them. Every other path is joined to
    the directory it is read from and judged where the kernel opens it
    (:func:`_physical_path`)."""
    if _depth > 3:
        return None
    words = _shell_words(command)
    if words is None:
        return None
    typed = words
    # The shell makes every redirection before the program runs, wherever
    # it stands: the program is the word behind them (`<& 0 cat f`,
    # `2>/dev/null bash -c ...`, `cat<f x`), and a file redirected in is
    # read from the shell's directory.
    argv, inputs = _split_redirects(words)
    typed_argv = argv
    argv, elevated, moved = _unwrap_for_read(argv)
    root = policy.get("_ws_root")
    trusted = policy.get("_trusted")
    from ctx.shsplit import split_spans

    ctx = shctx if shctx is not None else {
        "vars": {}, "fors": {}, "cwd": cwd, "cwd_log": cwd, "subst": False,
        "pwd_moves": _pwd_may_change(command, None),
        "marks": _mentions_root_marker(command) or _may_touch_files(command, split_spans(command))}
    # Physical, like every directory the hook follows (_physical_path); a
    # directory it cannot place is lost.
    placed = _physical_path(None, ctx.get("cwd") or cwd or root or "")
    base = placed or os.sep
    # Where the program runs: a wrapper's directory (`env -C ..`) moves its
    # relative operands, as a literal `cd` does, and so does `ctx run
    # --cwd DIR`, from the workspace root. The shell's own reads (`< f`,
    # `$(< f)`) stay put. Where a move cannot be followed (`env -C "$X"`,
    # `env -C ~-`), or the shell's own directory is lost (_dir_layout), the
    # program's directory is `lost`: its relative paths are asked about,
    # and so are a script's (`bash -c`).
    shell_lost = bool(ctx.get("cwd_lost")) or placed is None
    where = _follow_dirs(base, moved, ctx)
    marks = bool(ctx.get("marks")) or _mentions_root_marker(command)
    # Each `ctx run` taken off shortens the words, so this ends at a break.
    for _nest in range(len(" ".join(argv)) + 1):
        # `ctx run -- ctx run --cwd . -- cat f`: each one starts where the
        # one around it runs the command.
        run = _ctx_run_split(argv)
        if run is None:
            break
        if where is not None:
            where = _ctx_run_dir(run[0], run[1], where, marks, ctx)
        argv, again, more = _unwrap_for_read(_ctx_run_inner(run[0]))  # what `ctx run --` runs
        elevated = elevated or again
        if where is not None:
            where = _follow_dirs(where, more, ctx)
    else:
        where = None  # not reached: a guard should the words ever not shrink
    lost = shell_lost or where is None
    moved_at = where is not None and where != base
    at = where if where is not None else base
    # `$(< f)` reads f, wherever it stands. A file redirected in is opened
    # by the shell, from its directory, whatever the program does with it
    # (`read x < f`, `tr a b < f`, `done < f`, `bash -c '...' < f`). Into a
    # reader, or where the part names no program (a group's redirection:
    # `{ cat; } < f`), it is judged as the reader's operand. Into any other
    # program it is judged only where the hook can place it: outside the
    # workspace or a secret is asked about, while a lost directory or a
    # device is left as 1.9.0 left it, unjudged (`cd sub && while read l;
    # do ...; done < a.txt`, `tr -dc a-z < /dev/urandom`).
    operands = _SUBST_INPUT_RE.findall(command)
    reader = not argv or (os.path.basename(argv[0]) in _FILE_READERS
                          and not (os.path.basename(argv[0]) == "gzip" and not _gzip_prints(argv)))
    if reader:
        operands += inputs
    placed_only = [] if reader else inputs
    script_cls: str | None = None
    # A shell runs the file BASH_ENV names (ENV, when interactive) before
    # anything else: judged where the shell starts, as a file redirected
    # into a program that is not a reader is; and where it is assigned,
    # when a later part runs a shell (_startup_assigned).
    startup = (_shell_startup_files(argv, typed_argv[:len(typed_argv) - len(argv)], ctx)
               if argv and _shell_word(argv[0]) else [])
    assigned = _startup_assigned(typed_argv, ctx)
    if argv and os.path.basename(argv[0]) == "alias":
        # `alias ls='cat ../x'` and a later line: that line may run the value.
        script_cls = _alias_reads(argv, policy, cwd, ctx, _depth)
        if script_cls == "secret" or not (operands or placed_only or assigned):
            return script_cls
        argv = []
    if argv and _shell_word(argv[0]):
        script = _shell_script(argv)
        if script is not None:
            # The script starts where the program runs, lost where that is
            # lost, and lost where an OLDPWD, CDPATH or HOME assigned in
            # front changes where its cds go (`CDPATH=/ bash -c 'cd etc'`).
            # It starts lost too in a restricted shell (`bash -r`), where
            # every cd fails. A `$PWD` in it may be expanded by this shell
            # (inside double quotes) where this shell is: pwd_outer.
            start = {**ctx, "cwd": at, "cwd_log": at if moved_at else ctx.get("cwd_log") or at,
                     "cwd_lost": lost or _shell_restricted(argv)
                     or any(_DIR_NAME_RE.match(w) for w in typed if w != script),
                     "pwd_outer": _pwd_value(ctx)}
            script_cls = _script_read_verdict(script, policy, cwd, start, _depth + 1)
            if script_cls == "secret" or not (operands or placed_only or startup or assigned):
                return script_cls
            argv = []  # the rest of the shell's words name no file it reads
    prog = os.path.basename(argv[0]) if argv else ""
    own: list[str] = []  # read by the program, from where it runs
    execs: list[str] = []  # read by what find -exec runs, from where that runs
    exec_at, exec_lost = at, lost
    unnamed_root = False
    if prog == "find":
        found = _find_exec_roots(argv)
        if found is not None:
            own += found[0]
            execs += found[1]
            exec_where = _follow_dirs(at, found[2], ctx) if found[2] is not None else None
            exec_at, exec_lost = exec_where or at, lost or exec_where is None
            # A start point ctx cannot expand (`find "$X" -exec cat {} +`,
            # `find $(pwd)/.. ...`): the files the reader is handed lie
            # under a directory ctx cannot name, so they are `lost`.
            unnamed_root = any(_expand_word(r, ctx) is None for r in found[0])
    elif prog in _FILE_READERS and not (prog == "gzip" and not _gzip_prints(argv)):
        own += _reader_operands(prog, argv)
    if not (operands or own or execs or placed_only or startup or assigned):
        return script_cls
    worst: str | None = script_cls

    def note(cls: str | None, nonreader: bool = False) -> None:
        # A file redirected into a program that is not a reader (`nonreader`)
        # counts only where the hook can place it: outside, or a secret.
        nonlocal worst
        if nonreader and cls in ("lost", "not_file"):
            return
        if cls and _READ_CLASS_RANK[cls] > _READ_CLASS_RANK.get(worst or "", 0):
            worst = cls

    if unnamed_root:
        note("lost")
    for op, here, here_lost, nonreader in ([(o, base, shell_lost, False) for o in operands]
                                           + [(o, base, shell_lost, True) for o in placed_only]
                                           + [(o, base, shell_lost, True) for o in assigned]
                                           + [(o, at, lost, True) for o in startup]
                                           + [(o, at, lost, False) for o in own]
                                           + [(o, exec_at, exec_lost, False) for o in execs]):
        words = _expand_word(op, ctx)
        if words is None and _PWD_REF_RE.search(op):
            note("lost", nonreader)  # `${PWD%/*}/x`: made from a directory, not judged exactly
            continue
        if words is None and "${" in op:
            # Not resolved exactly (nested `${a:-${b:-/etc/x}}`, an alternate
            # `${a:+/etc/x}` of an unknown a): every literal path inside the
            # expansion may be the one read, so each is judged.
            words = [m.group(1) for m in _EXPANSION_LITERAL_RE.finditer(op)] or None
        if words is None:
            continue
        for w in words:
            for alt in (_brace_alternatives(w) if "{" in w else [w]) or ():
                p = _home_expand(_tilde_dir(alt, ctx))
                if _UNPLACED in p or (here_lost and not os.path.isabs(p)):
                    # Read where the hook cannot say (`$PWD` there, a
                    # relative path in a lost directory): `lost`, unless
                    # the name is a secret one wherever it is (`.env`).
                    note("secret" if _SECRET_PATH_RE.search(p.replace(_UNPLACED, ""))
                         else "lost", nonreader)
                    if worst == "secret":
                        return worst
                    continue
                if not os.path.isabs(p):
                    p = os.path.join(here, p)
                # Judged where the kernel opens it (_read_path_class and
                # _glob_class resolve it physically), never as normalised
                # text: `link/../f` is beside where link points.
                if _GLOB_CHARS_SET & set(p):
                    cls = _glob_class(p, root, trusted)
                    if cls != "skip":
                        note(cls, nonreader)
                    continue
                if _physical_path(os.path.dirname(p), "") == "/dev" and \
                        os.path.basename(p) == "null":
                    # Empty to read; `< /dev/null` is an idiom. Its directory
                    # is resolved (`/dev/./null`), not the name: a link named
                    # null may point anywhere.
                    continue
                cls = _read_path_class(p, root, trusted)
                if cls is None and elevated:
                    try:
                        os.stat(p)
                    except PermissionError:
                        cls = "outside"  # the elevated reader opens what we cannot see
                    except OSError:
                        pass
                note(cls, nonreader)
                if worst == "secret":
                    return worst
    return worst


def _shell_interactive(argv: list[str]) -> bool:
    """Whether a shell's options before its script or command string ask
    for an interactive shell (``sh -i``, ``bash -ic``)."""
    for a in argv[1:]:
        if a == "--" or not a.startswith("-"):
            return False
        if not a.startswith("--") and "i" in a[1:]:
            return True
    return False


def _shell_startup_files(argv: list[str], lead: list[str], ctx: dict[str, Any]) -> list[str]:
    """The files a shell ``argv`` runs before its own script: the value of
    ``BASH_ENV`` (bash, when not interactive) and, for an interactive shell,
    of ``ENV``, assigned in front of it (``lead``: ``BASH_ENV=f bash``,
    ``env BASH_ENV=f bash``) or earlier on the line (``export
    BASH_ENV=f; bash -c ...``). A value made at run time is not judged, as
    in 1.9.0."""
    names = ("BASH_ENV", "ENV") if _shell_interactive(argv) else ("BASH_ENV",)
    out: list[str] = []
    for name in names:
        given = [w.partition("=")[2] for w in lead if w.startswith(name + "=")]
        values = _expand_word(given[-1] if given else "$" + name, ctx)
        out += [v for v in values or () if v]
    return out


#: ``BASH_ENV=`` or ``ENV=`` as a word.
_STARTUP_ASSIGN_RE = _LazyRe(r"^(BASH_ENV|ENV)=")


def _startup_assigned(typed: list[str], ctx: dict[str, Any]) -> list[str]:
    """The values a part of only assignments, or a declaring builtin
    (``export BASH_ENV=f``, ``declare -x BASH_ENV=f``), gives ``BASH_ENV``
    (or ``ENV``) when a later part of the command runs a shell
    (``ctx["shells"]``; for ENV, an interactive one): that shell runs the
    file, read from where the shell starts, which the hook takes to be
    where the assignment stands (a cd between them is not followed: the
    name loses the directory, :data:`_DIR_NAME_RE`)."""
    later = [inter for start, inter in ctx.get("shells") or () if start > ctx.get("at", -1)]
    if not later or not typed or not (
            typed[0] in _DECL_BUILTINS or all(_ENV_ASSIGN_RE.match(w) for w in typed)):
        return []
    out: list[str] = []
    for w in typed:
        m = _STARTUP_ASSIGN_RE.match(w)
        if m and (m.group(1) == "BASH_ENV" or any(later)):
            out += [v for v in _expand_word(w[m.end():], ctx) or () if v]
    return out


def _shell_parts(spans: list[tuple[str, int, int]]) -> tuple[tuple[int, bool], ...]:
    """Where the parts that run a shell start (past redirections,
    assignments and wrappers: ``env X=1 bash -c ...``), each with whether
    the shell is interactive (:func:`_shell_interactive`)."""
    out: list[tuple[int, bool]] = []
    for seg, start, _end in spans:
        words = _shell_words(seg)
        if words is None:
            continue
        argv = _unwrap_for_read(_split_redirects(words)[0])[0]
        if argv and _shell_word(argv[0]):
            out.append((start, _shell_interactive(argv)))
    return tuple(out)


def _alias_reads(argv: list[str], policy: dict[str, Any], cwd: str | None,
                 ctx: dict[str, Any], _depth: int) -> str | None:
    """The strictest Read-rule class over the values of an ``alias``
    part's definitions (``alias ls='cat ../x'``) when a later line of the
    command follows it: that line may run one (bash with
    ``expand_aliases``, dash always). An alias used on its own line only
    (``alias ll='ls -l'; ll``) is not expanded there, and is not judged."""
    at = ctx.get("at")
    if at is None or not any(k > at for k in ctx.get("newlines") or ()):
        return None
    worst: str | None = None
    for w in argv[1:]:
        name, eq, value = w.partition("=")
        if not eq or name.startswith("-"):
            continue
        cls = _script_read_verdict(value, policy, cwd, ctx, _depth + 1)
        if cls and _READ_CLASS_RANK[cls] > _READ_CLASS_RANK.get(worst or "", 0):
            worst = cls
    return worst


def _script_read_verdict(script: str, policy: dict[str, Any], cwd: str | None,
                         shctx: dict[str, Any] | None, _depth: int = 0) -> str | None:
    """The strictest Read-rule class over every part of a shell script (a
    ``bash -c`` string), each part seeing the bindings and ``cd`` in effect
    where it stands."""
    from ctx.shsplit import split_spans

    stripped = script.strip(_SH_BLANKS)
    fed: list[bool] = []
    spans = (split_spans(stripped, fed=fed) if _SHELL_META_RE.search(stripped)
             else [(stripped, 0, len(stripped))])
    if not spans:
        return None
    ctx = _shell_context_start(stripped, cwd, shctx, spans, _fed_parts(fed))
    worst: str | None = None
    for index, (seg, start, _end) in enumerate(spans):
        ctx = _shell_context_at(ctx, index, start)
        cls = _read_rule_verdict(seg, policy, cwd, ctx, _depth)
        if cls and _READ_CLASS_RANK[cls] > _READ_CLASS_RANK.get(worst or "", 0):
            worst = cls
            if cls == "secret":
                return cls
        ctx = _shell_context_step(ctx, seg, index, stripped)
    return worst


def _apply_read_rule(decision: dict[str, Any], command: str, policy: dict[str, Any],
                     cwd: str | None, shctx: dict[str, Any] | None) -> dict[str, Any]:
    """The Read rule laid over the command's own (base) decision. Every
    protection base had runs first and keeps its answer: a repo-committed
    deny, a safety ask, an in-place edit ask. A user allow
    (``allow_commands``, a promoted signature) keeps its allow unless the
    file is a secret path. Only a decision about volume is replaced."""
    if not isinstance(decision, dict) or not command:
        return decision
    if decision.get("decision") == "deny" and decision.get("_safety"):
        return decision
    if "CTX_CONTEXT_GUARD: in-place" in str(decision.get("reason") or ""):
        return decision
    text = command.strip(_SH_BLANKS)
    verdict = _read_rule_verdict(text, policy, cwd, shctx)
    if command.strip() != text and verdict != "secret":
        # Whitespace the shell does not split on at an end of the line: the
        # shell runs it as part of a word (`\vsudo` is not found), but a host
        # that trims the line first (JavaScript's trim takes a vertical tab
        # or a no-break space) runs the other reading. Judge both.
        other = _read_rule_verdict(command.strip(), policy, cwd, shctx)
        if other and _READ_CLASS_RANK[other] > _READ_CLASS_RANK.get(verdict or "", 0):
            verdict = other
    if not verdict:
        return decision
    if decision.get("_safety") or _is_safety_ask(decision):
        return decision
    if decision.get("_user_allow") and verdict != "secret":
        return decision
    out = _reader_force_ask(verdict)
    if verdict in ("outside", "lost"):
        # A trusted host permission rule that allows this command may keep
        # base's decision for outside-root asks (never for secret paths or
        # non-regular devices/FIFOs): see _host_allow_keeps_base.
        out["_read_rule"] = "1"
        out["_base"] = decision
    return out


def _host_allow_keeps_base(decision: dict[str, Any], payload: dict[str, Any],
                           flavor: str, ws_root: str | None) -> dict[str, Any]:
    """An outside-read ask (never a secret or device/FIFO ask) on a command
    the user's own trusted host rules explicitly allow is withdrawn so base's
    decision stands. Claude Code: trusted user/managed allow rules from
    ctx.ccperm, with refusal checks (deny, ask, blockReadsOutsideWorkingDirectories,
    unknown sources) enforced first and no built-in READ_ONLY lexical fallback.
    Antigravity: global allow rules only (never repo-local project rules), with
    deny/ask/unknown checks enforced first."""
    if not isinstance(decision, dict) or not decision.get("_read_rule"):
        return decision
    base = decision.pop("_base", None)
    decision.pop("_read_rule", None)
    if not str(decision.get("reason") or "").startswith(_OUTSIDE_READ_REASONS):
        return decision
    command = (_tool_command(payload) or "").strip()
    keep = base if isinstance(base, dict) else dict(DECISION_ALLOW)
    try:
        if flavor == "claude-code":
            from ctx import ccperm

            cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ws_root
            rules = ccperm.cached_rules(ws_root, cwd)
            refusal, _ = ccperm.refusal_verdict(command, payload, ws_root, rules)
            if refusal != "none" or rules.get("unknown"):
                return decision
            allows = list(rules.get("allow") or ())
            if not allows:
                return decision
            from ctx.shsplit import split_segments

            raw_segments = split_segments(command)
            if not raw_segments:
                return decision
            for seg in raw_segments:
                words = ccperm._strip(ccperm._words(seg))
                if not words:
                    return decision
                if ccperm.explicitly_allowed(words, allows):
                    continue
                # Allow pure stdin filter segments in a pipeline (e.g. `cat /etc/hosts | head -3`)
                # only when the segment carries zero file/path operands or redirects.
                if (
                    words[0] in ccperm.READ_ONLY
                    and not ccperm._file_args(seg)
                    and all(w.startswith("-") and "=" not in w for w in words[1:])
                ):
                    continue
                return decision
            return keep
        elif flavor == "antigravity":
            from ctx import agyperm

            rules, unknown = agyperm.load_rules()
            if unknown or agyperm._inline_settings():
                return decision
            refuse = (
                rules["global"]["deny"]
                + rules["project"]["deny"]
                + rules["global"]["ask"]
                + rules["project"]["ask"]
            )
            if any(agyperm._could_match(body, command) for body in refuse):
                return decision
            # Only trusted global user allow rules may withdraw outside-read asks;
            # never trust repo-controlled project allow rules.
            allows = rules["global"]["allow"]
            if any(agyperm._proves_allowed(body, command) for body in allows):
                return keep
    except Exception:
        return decision
    return decision


_OUTSIDE_READ_REASON = (
    "CTX_CONTEXT_GUARD: path resolves outside the active workspace. "
    "Confirm outside-root access explicitly or pass --workspace."
)
#: The ``lost`` class: ctx cannot say where the file is, so it does not
#: say the file is outside. Asked about (refused on Codex) and kept on every
#: host like the outside reason (_OUTSIDE_READ_REASONS).
_LOST_DIR_READ_REASON = (
    "CTX_CONTEXT_GUARD: ctx cannot tell whether this path resolves outside the active "
    "workspace: it does not know which directory the file is read from (a directory "
    "change or script ctx does not follow, a wrapper directory or find start point it "
    "cannot name, or a $PWD, $OLDPWD or ~- it does not compute). Confirm it explicitly, "
    "or name the file by an absolute path or run the command as env -C DIR ..."
)
#: The Read rule's asks a trusted host allow rule may withdraw
#: (_host_allow_keeps_base): the file is, or may be, outside the workspace.
_OUTSIDE_READ_REASONS = (_OUTSIDE_READ_REASON, _LOST_DIR_READ_REASON)
_NOT_FILE_READ_REASON = (
    "CTX_CONTEXT_GUARD: path is not a regular file (a device, FIFO or socket); "
    "reading it may never end. Confirm it explicitly."
)
#: How every Read-rule ask's reason starts, a secret's included.
_READ_REASON_HEADS = (*_OUTSIDE_READ_REASONS, _NOT_FILE_READ_REASON,
                      "CTX_CONTEXT_GUARD: secret-bearing path")


def _reader_force_ask(verdict: str) -> dict[str, Any]:
    """The decision the Read guard gives a file of this class, as a shell
    reader's decision: the same reason, kept on every host (safety class)."""
    if verdict == "secret":
        return _secret_path_force_ask()
    d = _force_ask({"outside": _OUTSIDE_READ_REASON,
                    "lost": _LOST_DIR_READ_REASON}.get(verdict, _NOT_FILE_READ_REASON))
    d["_safety"] = "1"
    return d


def _text_reader_verdict(prog: str, raw_argv: list[str], argv: list[str],
                         cwd: str | None, policy: dict[str, Any]) -> str:
    """``allow``, ``capture`` or ``unknown`` for a standalone text reader.
    Captured only when it is the real tool (a bare name, no environment
    prefix: ``./sort`` is a workspace script, ``LD_PRELOAD=… sort`` is not
    the tool) doing a plain read of workspace files. ``seq`` is sized by its
    arguments: at most the head/tail cap runs natively like ``head -n N``,
    at most a million lines is captured, anything else is unknown."""
    prefix = raw_argv[: len(raw_argv) - len(argv)]
    if "/" in argv[0] or any(_ENV_ASSIGN_RE.match(t) or os.path.basename(t) == "env"
                             for t in prefix):
        return "unknown"
    if _text_reader_writes(prog, argv):
        return "unknown"
    if prog == "seq":
        n = _seq_lines(argv)
        if n is None or n > _SEQ_CAPTURE_MAX:
            return "unknown"
        return "allow" if n <= int(policy.get("_head_tail_max", _HEAD_TAIL_MAX)) else "capture"
    if prog == "sort" and any(_short_cluster_has(a, "T") or a.startswith("--te")
                              for a in argv[1:]):
        return "unknown"  # -T DIR / --temporary-directory: writes outside the read
    if _operand_outside(argv, cwd, policy.get("_ws_root")):
        return "unknown"
    return _operands_resolve(argv, cwd, policy.get("_ws_root"))


def _count_value(rest: list[str], *flags: str) -> int | None:
    """The integer given to any of ``flags`` (``-n 5``, ``-n5``, ``--x=5``,
    ``--x 5``), or None. ``-N`` counts as ``-n N`` when ``-n`` is a flag."""
    for i, a in enumerate(rest):
        if a == "--":
            break
        raw = None
        for f in flags:
            if a == f and i + 1 < len(rest):
                raw = rest[i + 1]
            elif f.startswith("--") and a.startswith(f + "="):
                raw = a[len(f) + 1:]
            elif not f.startswith("--") and a.startswith(f) and a[len(f):].isdigit():
                raw = a[len(f):]
        if raw is None and "-n" in flags and re.fullmatch(r"-\d+", a):
            raw = a[1:]
        if raw is not None and raw.isdigit() and int(raw) >= 1:
            return int(raw)  # 0 means "no limit" to git: not a bound
        if raw is not None:
            return None
    return None


def _git_listing_bounded(sub: str, rest: list[str], cap: int) -> bool:
    """Is this git listing bounded by its own arguments? Only forms whose
    output cannot grow with the repository: ``grep -q``, ``rev-list
    --count`` (one number), ``rev-list -n N`` without objects,
    ``for-each-ref --count=N``, ``show-ref --verify/--exists/-q``, and a
    non-recursive ``ls-tree`` (one directory, like plain ``ls``). ``grep
    -c``/``-l`` print a line per matching file, ``ls-files`` and
    ``ls-remote`` have no bounded form: they stay captured."""
    opts = rest[:rest.index("--")] if "--" in rest else rest
    if sub == "grep":
        # With -e/-f the pattern is an option value, so a `-q` may be the
        # pattern itself (`git grep -e -q PAT` prints matches).
        if any(a in ("-e", "-f") or a.startswith(("-e", "-f", "--regexp", "--file"))
               for a in opts):
            return False
        return "-q" in opts or "--quiet" in opts
    if sub == "rev-list":
        if "--count" in opts:
            return True
        if any(a.startswith("--objects") or a in ("--disk-usage",) for a in opts):
            return False
        n = _count_value(opts, "-n", "--max-count")
        return n is not None and n <= cap
    if sub == "for-each-ref":
        n = _count_value(opts, "--count")
        return n is not None and n <= cap
    if sub == "show-ref":
        return any(a in ("--verify", "--exists", "-q", "--quiet") for a in opts)
    if sub == "ls-tree":
        return not any(a == "-r" or _short_cluster_has(a, "r") for a in opts)
    return False


def _extract_line_count(argv: list[str]) -> int | None:
    # A sign-prefixed argument flips head/tail into unbounded mode:
    # ``tail -n +N`` prints from line N to EOF; ``head -n -N`` prints all but
    # the last N. Both are effectively ``cat`` and must NOT be read as a small
    # bounded count. Return None (→ the deny/rewrite path) for those.
    def _count(raw: str) -> int | None:
        if raw[:1] in ("+", "-"):
            return None
        try:
            return abs(int(raw))
        except ValueError:
            return None

    # Byte-count flags first: they bound the same read in a different unit,
    # and the line guard was blind to them entirely.
    for i, a in enumerate(argv[1:], start=1):
        raw_bytes: str | None = None
        if a in ("-c", "--bytes") and i + 1 < len(argv):
            raw_bytes = argv[i + 1]
        elif a.startswith("--bytes="):
            raw_bytes = a.split("=", 1)[1]
        elif a.startswith("-c") and len(a) > 2:
            raw_bytes = a[2:]
        if raw_bytes is not None:
            nbytes = _count(raw_bytes)
            # Unparseable, signed (unbounded mode), or simply too big.
            if nbytes is None or nbytes > _HEAD_TAIL_MAX_BYTES:
                return None
            return 1  # a genuinely small byte slice is a bounded read

    for i, a in enumerate(argv[1:], start=1):
        if a in ("-n", "--lines") and i + 1 < len(argv):
            return _count(argv[i + 1])
        if a.startswith("-n") and len(a) > 2:
            return _count(a[2:])
        m = re.match(r"^-(\d+)$", a)
        if m:
            return int(m.group(1))
    return 10  # head/tail default is bounded


def _ledger_charge(workspace_root: str | None, session_id: str, nbytes: int) -> int:
    """Add ``nbytes`` to the per-session native-read counter and return the
    new cumulative total. The ledger is a single ASCII integer at
    ``<workspace>/.ctx-session-reads/<session_id>.count``. Fail-open by
    contract: any IO or parse problem returns 0 (no pressure is ever applied
    because of a broken ledger, and this function never raises)."""
    if not workspace_root:
        return 0
    try:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id)[:80] or "unknown"
        ledger_dir = session_reads_dir(workspace_root)
        os.makedirs(ledger_dir, exist_ok=True)
        path = os.path.join(ledger_dir, safe + ".count")
        # Parallel tool calls fire hooks concurrently; an advisory flock
        # makes the read-modify-write atomic so charges are never lost.
        # fcntl is stdlib (POSIX); on platforms without it the original
        # racy-but-fail-open behavior is preserved.
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            try:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            except ImportError:
                pass
            raw = os.read(fd, 64)
            try:
                total = int(raw.decode("ascii").strip() or 0)
            except ValueError:
                total = 0
            total += int(nbytes)
            payload = str(total).encode("ascii")
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload)
            os.ftruncate(fd, len(payload))
            return total
        finally:
            os.close(fd)  # closing releases the flock
    except Exception:
        return 0


def _price_note(size_bytes: int, workspace_root: str | None) -> str:
    """Priced-context signpost (docs/PRICED-CONTEXT.md, M1): the cost of a
    read in the agent's native currency, relativized to its window when the
    proxy's ground truth is available. Measured cost: ~0.003 ms. Fail-open
    to an empty string — a price tag must never break a decision."""
    try:
        tok = max(1, size_bytes // 4)
        from ctx.textutil import fmt_tokens_coarse

        note = f"{fmt_tokens_coarse(tok)} tok"
        # NB: no `isinstance(limit, bool)` guard — the original had none, and
        # a wide mechanical edit is not the place to change what a nonsense
        # `"context_limit": true` renders as.
        limit = read_window_doc(workspace_root).get("context_limit")
        if isinstance(limit, int) and limit > 0:
            note += f" ≈ {max(1, round(100 * tok / limit))}% of window"
        return f" ({note})"
    except Exception:
        return ""


def _outline_hint(path_str: str) -> str:
    """Menu line for structured files: the priced symbol outline verb."""
    if path_str.endswith(".py"):
        return "or:  ctx stats repo:<relative-path>   (priced symbol outline)\n"
    return ""


def _read_budget_reason(total: int) -> str:
    return (
        f"CTX_CONTEXT_GUARD: session native-read budget exceeded "
        f"(~{total // 1024} KiB raw reads); reads are now bounded — use "
        "ctx search repo: '<pattern>' or ctx get repo:<path> "
        "--symbol/--lines for targeted evidence"
    )


def _deny_commands_match(fragment: str, policy: dict[str, Any]) -> list[str] | None:
    """The repo-committed ``[guard] deny_commands`` prefix match for a command
    fragment, or None. Returns the parsed argv so the caller can build the
    canonical denial.

    Split out so an allow-shortcut can consult the SAFETY class without
    inheriting volume-class steering. The two are different questions and a
    redirect only answers one of them: `pytest > out.log 2>&1` genuinely
    solves the volume problem, but no amount of redirection makes a command
    the repo deliberately forbade acceptable to run.
    """
    try:
        argv = _unwrap(shlex.split(fragment.strip()))
    except ValueError:
        return None
    if not argv:
        return None
    canonical = " ".join(argv)
    for prefix in policy.get("deny_commands", []):
        if _restricts_match(canonical, prefix):
            return argv
    return None


def _grants_match(canonical: str, prefix: str) -> bool:
    """Prefix match for a rule that GRANTS authority, at a token boundary.

    config.py documents these as "prefix matches against the canonical
    argv", and the match was a raw ``str.startswith`` -- so a prefix ending
    mid-token matched a different token that merely shares its opening
    characters. An ``allow_commands`` entry of ``git push origin main`` also
    matched ``git push origin main-hotfix --force``: a different branch,
    admitted by a rule written to scope pushes to one. Same class as a path
    glob whose ``*`` crosses a ``/``, an intent keyword firing inside
    "sprint", and an MCP provider named ``git`` absorbing ``github``'s
    invocations -- the fourth on this branch.

    A prefix still matches the same command with extra ARGUMENTS -- that is
    what makes it a prefix -- but only when the next character ends the token
    it stopped on.
    """
    prefix = prefix.strip()
    if not prefix:
        return False
    return canonical == prefix or canonical.startswith(prefix + " ")


def _restricts_match(canonical: str, prefix: str) -> bool:
    """Prefix match for a rule that RESTRICTS -- deliberately unbounded.

    The asymmetry is the same one already documented for ``has_meta`` a few
    lines below: denying more is always safe, allowing more is not. A
    ``deny_commands`` entry of ``rm -rf /tmp/scratch`` should keep covering
    ``rm -rf /tmp/scratch/inner``, and tightening it to a token boundary
    would have quietly NARROWED a safety rule while fixing the grant side --
    a fix in one direction that opens a hole in the other.
    """
    prefix = prefix.strip()
    return bool(prefix) and canonical.startswith(prefix)


def _pressured_window(max_lines: int, total: int, budget: int) -> int:
    """Line window for a bounded read, tightened by how far the session has
    already overrun its read budget.

    Two properties this must have, both learned from a measured failure
    (evals/devex/, harnessed arm: 167 native reads landed 796 KiB against a
    256 KiB budget):

    * **It escalates.** The old throttle was a single binary step — one fixed
      window the moment the budget was crossed, identical at 1.01x and at
      6.3x overrun. A session already 6x over kept paying the same toll, so
      133 post-budget reads still averaged ~4 KiB apiece.
    * **It applies to large files too.** The large-file branch returned before
      the ledger was ever consulted, so files over ``max_inline_bytes`` — the
      reads that dominate the flood — were the *only* ones exempt from session
      pressure. Measured max read stayed ~15 KiB before and after the budget
      was crossed, because those reads never saw it.

    At or under budget the window is unchanged. At exactly the budget it
    reproduces the previous over-budget behaviour (``max_lines // 4``), then
    tightens hyperbolically with the overrun ratio, floored so a bounded read
    still carries enough lines to be worth reading at all."""
    if budget <= 0 or total <= budget:
        return max_lines
    over = total / budget
    return max(_OVER_BUDGET_MIN_LINES, int(max_lines / (4 * over)))


#: Token budget for the outline that answers a whole-file read. A 64 KB
#: Python module (~16k tok) outlines to ~1k tok at this budget; the first
#: 240-line page it replaces was ~2.5k tok and showed 14% of the file.
_OUTLINE_BUDGET_TOKENS = 1200


def _whole_file_read(tool_input: dict[str, Any] | None) -> bool:
    """A Read that asked for the file, not a slice of it."""
    if not tool_input:
        return False
    return not any(
        isinstance(tool_input.get(k), int) and not isinstance(tool_input.get(k), bool)
        and tool_input.get(k) > 0
        for k in ("offset", "limit", "start_line", "end_line", "StartLine", "EndLine")
    )


def _skeleton_outline_for(path_str: str, workspace_root: str | None, size: int,
                          range_hint: str = "Read with offset and limit",
                          policy: dict[str, Any] | None = None) -> str | None:
    """The map of a large code file, for a Read that wanted all of it.

    Measured on DeepSWE (cattrs, haiku): every whole-file Read of the 64 KB
    converters.py came back as its first 240 lines, ~2.5k tokens showing 14%
    of the file and no structure, and the session paged on from there. The
    skeleton (tree-sitter / ctags / stdlib ast / stdlib regex, with line ranges
    and minted spans) is ~1k tokens for all symbols and makes the next read a
    targeted one. Slice reads (offset/limit) are never touched. Fail-open:
    any problem returns None and the bounded first page applies as before."""
    try:
        from ctx.skeleton import language_for, outline_code_file, skeleton_for, skeleton_outline

        if not language_for(path_str):
            return None
        rel: str | None = None
        if workspace_root:
            try:
                cand = os.path.relpath(path_str, workspace_root).replace(os.sep, "/")
                if not cand.startswith(".."):
                    rel = cand
            except ValueError:
                rel = None
        if rel is not None and workspace_root:
            from ctx.store import Store
            from ctx.workspace import resolve_workspace

            ws = resolve_workspace(workspace_root)
            store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
            sk = skeleton_for(store, ws, rel)
            if not sk.get("symbols"):
                return None
            outline = skeleton_outline(sk, _OUTLINE_BUDGET_TOKENS)
            return (
                f"CTX_CONTEXT_GUARD: whole-file read of a {size:,}-byte code file "
                f"(~{size // 4:,} tok). Its map is below instead of the first page; "
                f"read what you need by range ({range_hint}) or by "
                f"symbol (ctx get repo:{rel} --symbol <Name>).\n" + outline
            )
        outline = outline_code_file(
            path_str,
            _redaction_policy(policy or {}),
            _OUTLINE_BUDGET_TOKENS,
        )
        if not outline:
            return None
        return (
            f"CTX_CONTEXT_GUARD: whole-file read of a {size:,}-byte code file "
            f"(~{size // 4:,} tok). Its map is below instead of the first page; "
            f"read what you need by range ({range_hint}).\n" + outline
        )
    except Exception:
        return None


_MARKDOWN_SUFFIXES = (".md", ".markdown", ".mdx")
_BINARY_DOC_SUFFIXES = (
    ".docx", ".xlsx", ".xlsm", ".pptx", ".odt", ".ods", ".odp", ".epub",
    ".sqlite", ".sqlite3", ".db",
)
_ARCHIVE_SUFFIXES = (".zip", ".whl", ".jar", ".tar", ".tgz", ".tar.gz", ".gz")
_MARKUP_SUFFIXES = (".html", ".htm", ".xhtml", ".xml", ".svg", ".rss", ".atom")
_CONFIG_SUFFIXES = (
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".tf", ".hcl",
    ".sql", ".proto", ".graphql", ".gql",
)
_COMM_SUFFIXES = (".eml", ".mbox", ".ics", ".vcf", ".srt", ".vtt")
_DELIM_SUFFIXES = (".csv", ".tsv")
_PLAIN_TEXT_SUFFIXES = (".txt", ".text", ".out")


def _document_outline_for(
    path_str: str,
    workspace_root: str | None,
    size: int,
    policy: dict[str, Any],
    range_hint: str = "Read with offset and limit",
    *,
    binary_only: bool = False,
    include_plain_text: bool = False,
) -> str | None:
    """Structural outline for whole-file reads of knowledge-work files
    (Office/ODF/EPUB, SQLite, archives, notebooks, HTML/XML/SVG, YAML/TOML/
    SQL/Proto/HCL, EML/MBOX/ICS/SRT, CSV/TSV). Pure suffix pre-check so normal
    source reads import nothing and pay zero syscalls. Fail-open."""
    low = path_str.lower()
    rel: str | None = None
    if workspace_root:
        try:
            cand = os.path.relpath(path_str, workspace_root).replace(os.sep, "/")
            if not cand.startswith(".."):
                rel = cand
        except ValueError:
            rel = None

    try:
        if low.endswith(_BINARY_DOC_SUFFIXES) or low.endswith(_ARCHIVE_SUFFIXES):
            from ctx.containers import outline_container_file

            res = outline_container_file(path_str, _redaction_policy(policy), repo_rel=rel)
            if not res:
                return None
            fmt, outline = res
            return (
                f"CTX_CONTEXT_GUARD: whole-file read of a {size:,}-byte {fmt} file "
                f"(~{size // 4:,} tok if raw). Its structural map is below instead of raw "
                f"binary bytes; extract specific parts with ctx get --part.\n" + outline
            )
        if binary_only:
            return None
        if low.endswith(".ipynb"):
            from ctx.digest.nbprof import outline_file as nb_outline

            outline = nb_outline(path_str, _redaction_policy(policy), repo_rel=rel)
            if not outline:
                return None
            return (
                f"CTX_CONTEXT_GUARD: whole-file read of a {size:,}-byte Jupyter notebook "
                f"(~{size // 4:,} tok). Its cell outline is below (base64 images omitted); "
                f"read individual cells with ctx get --part cell:<N>.\n" + outline
            )
        kind_label = ""
        outline = None
        if low.endswith(_MARKUP_SUFFIXES):
            from ctx.digest.markupprof import outline_file as mk_outline

            kind_label = "markup"
            outline = mk_outline(path_str, _redaction_policy(policy))
        elif low.endswith(_CONFIG_SUFFIXES):
            from ctx.digest.cfgprof import outline_file as cfg_outline

            kind_label = "config/schema"
            outline = cfg_outline(path_str, _redaction_policy(policy))
        elif low.endswith(_COMM_SUFFIXES):
            from ctx.digest.commprof import outline_file as cm_outline

            kind_label = "communication/transcript"
            outline = cm_outline(path_str, _redaction_policy(policy))
        elif low.endswith(_DELIM_SUFFIXES):
            from ctx.digest.delimprof import outline_file as dm_outline

            kind_label = "delimited table"
            outline = dm_outline(path_str, _redaction_policy(policy))
        elif include_plain_text and low.endswith(_PLAIN_TEXT_SUFFIXES):
            from ctx.digest.textoutline import outline_file as txt_outline

            kind_label = "structured text"
            outline = txt_outline(path_str, _redaction_policy(policy))
        if not outline:
            return None
        repo_hint = (
            f", ctx get repo:{rel} --lines A:B, or ctx search repo:{rel} '<pattern>' --context 3"
            if rel else ""
        )
        return (
            f"CTX_CONTEXT_GUARD: whole-file read of a {size:,}-byte {kind_label} file "
            f"(~{size // 4:,} tok). Its structural outline is below instead of the first "
            f"page; read what you need by range ({range_hint}){repo_hint}.\n" + outline
        )
    except Exception:
        return None


def _markdown_outline_for(
    path_str: str,
    workspace_root: str | None,
    size: int,
    policy: dict[str, Any],
    range_hint: str = "Read with offset and limit",
) -> str | None:
    """ATX heading map for a whole-file read of a large Markdown document,
    mirroring :func:`_skeleton_outline_for` for source code. Fail-open."""
    if not path_str.lower().endswith(_MARKDOWN_SUFFIXES):
        return None
    try:
        from ctx.digest.mdprof import outline_file

        outline = outline_file(path_str, _redaction_policy(policy))
        if not outline:
            return None
        repo_hint = ""
        if workspace_root:
            try:
                rel = os.path.relpath(path_str, workspace_root).replace(os.sep, "/")
                if not rel.startswith(".."):
                    repo_hint = f" or ctx get repo:{rel} --lines A:B"
            except ValueError:
                pass
        return (
            f"CTX_CONTEXT_GUARD: whole-file read of a {size:,}-byte markdown file "
            f"(~{size // 4:,} tok). Its section outline is below instead of the first "
            f"page; read what you need by range ({range_hint}){repo_hint}.\n" + outline
        )
    except Exception:
        return None


#: Antigravity's view_file takes a line range, not offset/limit (hooks
#: reference, supported tools: "AbsolutePath, StartLine (optional), EndLine
#: (optional)"). A read in that style is bounded by its own range, and any
#: advice to it must name those parameters.
_RANGE_KEYS = ("StartLine", "EndLine")


def _range_style(tool_input: dict[str, Any] | None) -> bool:
    # ``AbsolutePath``: view_file. ``Path``: read_file, which replaced it in
    # agy's default toolset and takes the same StartLine/EndLine (1-based,
    # inclusive: live 1.5.5 answered StartLine=2 EndLine=3 with "Showing
    # lines 2-3 of 10").
    return isinstance(tool_input, dict) and (
        "AbsolutePath" in tool_input or "Path" in tool_input
        or any(k in tool_input for k in _RANGE_KEYS))


def _range_span(tool_input: dict[str, Any] | None) -> int | None:
    """Lines a StartLine/EndLine read asks for, or None when unbounded."""
    if not isinstance(tool_input, dict):
        return None
    a, b = tool_input.get("StartLine"), tool_input.get("EndLine")
    if (isinstance(a, int) and isinstance(b, int) and not isinstance(a, bool)
            and not isinstance(b, bool) and b >= a >= 0):
        return b - a + 1
    return None


#: How far into a file the range-read byte check may scan before it gives
#: up and answers "too large" (the safe side). Only files over the inline
#: budget are scanned at all.
_RANGE_SCAN_CAP = 8 * 1024 * 1024


def _range_scan(path: str, start0: int, want: int, budget: int) -> tuple[int, int | None]:
    """Bytes in ``want`` lines starting at 0-based line ``start0``, bounded.

    Returns ``(fit, nbytes)``: ``fit`` is how many whole lines from
    ``start0`` fit in ``budget`` bytes (at most ``want``); ``nbytes`` is the
    range's size when all of it fits (end of file counts as fitting), else
    None. Reads in bounded pieces -- a 4 MB single line is never held whole
    -- and stops after ``_RANGE_SCAN_CAP`` bytes, answering None (too large).
    """
    scanned = 0
    try:
        with open(path, "rb") as fh:
            line = 0
            while line < start0:  # skip to the range, counting newlines only
                piece = fh.readline(65536)
                if not piece:
                    return 0, 0  # range starts past the end: nothing to read
                scanned += len(piece)
                if scanned > _RANGE_SCAN_CAP:
                    return -1, None  # start not located within the cap
                if piece.endswith(b"\n"):
                    line += 1
            fit, nbytes = 0, 0
            while fit < want:
                current = 0
                while True:  # one line, in pieces no larger than the budget allows
                    piece = fh.readline(max(1, budget - nbytes - current + 1))
                    current += len(piece)
                    if not piece or piece.endswith(b"\n") or nbytes + current > budget:
                        break
                if nbytes + current > budget:
                    return fit, None
                if current == 0:
                    return fit, nbytes  # end of file inside the range
                nbytes += current
                fit += 1
                if not piece.endswith(b"\n"):
                    return fit, nbytes  # last line, no trailing newline
            return fit, nbytes
    except OSError:
        return 0, None


def _range_advice(tool_input: dict[str, Any], path_str: str, workspace_root: str | None,
                  size: int, limit: int, window: int, note: str) -> dict[str, Any]:
    """Deny an over-budget StartLine/EndLine read with advice that works there.

    The saved Antigravity reference names view_file's parameters
    (AbsolutePath, StartLine, EndLine, IsSkillFile) but not whether lines
    start at 0 or 1, so the range is measured as the union of both readings
    (0-based lines ``StartLine-1 .. EndLine``): a range admitted here is
    within budget whichever the host means. ``0..0`` is therefore the first
    line. When even one line is over budget, only a byte-addressed read can
    help, and the advice names it.
    """
    a = tool_input.get("StartLine") if isinstance(tool_input.get("StartLine"), int) else 1
    a = max(int(a), 0)
    start0 = max(a - 1, 0)
    asked = _requested_range(tool_input)
    fit, _n = _range_scan(path_str, start0, window, limit)
    b = tool_input.get("EndLine") if isinstance(tool_input.get("EndLine"), int) else a + window - 1
    rel = path_str
    if workspace_root:
        try:
            rel = os.path.relpath(path_str, workspace_root).replace(os.sep, "/")
        except ValueError:
            pass
    end = start0 + fit - 1  # the union reading of (a, end) is exactly ``fit`` lines
    if asked is not None and asked[1] is not None:
        end = min(end, asked[1])  # never past the end that was asked for
    if fit < 0 or start0 > 0:
        # Byte offsets of a later range are not known (and past the scan cap
        # not even its start), so the advice addresses the requested lines;
        # `ctx get --lines` bounds its own output with a continuation.
        addr = f"--lines {max(a, 1)}:{max(b, a, 1)}  (ctx bounds it and names the continuation)"
    else:
        addr = f"--bytes 1:{limit}  (1-based byte span)"
    reason = (f"CTX_CONTEXT_GUARD: that line range of this {size}-byte file is over the "
              f"{limit}-byte inline budget (view_file bounds lines, not bytes).\n"
              f"Use: ctx get repo:{rel} {addr}\n"
              f"or:  ctx search repo:{rel} '<pattern>' --context 3" + note)
    decision: dict[str, Any] = _deny(reason)
    # A bound only ever narrows the request: same start, an earlier end. A
    # request that cannot be honoured that way (a bad start, an end before
    # the start, a first line already over budget) is denied with the advice
    # above rather than served a different region.
    if asked is not None and asked[0] == a and end >= max(a, 1):
        decision["_rewrite"] = {
            "fields": {"StartLine": a, "EndLine": end},
            # Its own first line: lesson decay keys on the first line, and the
            # deny above must not decay this one within the same call.
            "reason": (f"CTX_CONTEXT_GUARD: a view_file range that fits is StartLine={a} to "
                       f"EndLine={end}; the one asked for is over the {limit}-byte inline "
                       "budget.\n" + reason.split("\n", 1)[1].replace("Use:", "Or use:", 1)),
        }
    return decision


def _requested_range(tool_input: dict[str, Any] | None) -> tuple[int, int | None] | None:
    """``(start, end)`` of a StartLine/EndLine read, 1-based; ``start`` is 1
    when absent and ``end`` None when absent. None when the request is not a
    valid range (a start below 1, an end before the start, a non-integer)."""
    ti = tool_input if isinstance(tool_input, dict) else {}
    a, b = ti.get("StartLine"), ti.get("EndLine")
    if a is None:
        a = 1
    if not isinstance(a, int) or isinstance(a, bool) or a < 1:
        return None
    if b is None:
        return a, None
    if not isinstance(b, int) or isinstance(b, bool) or b < a:
        return None
    return a, b


def _bound_fields(tool_input: dict[str, Any] | None, lines: int) -> dict[str, int]:
    """The input fields that bound a read to ``lines`` lines, in the tool's own
    terms. For a StartLine/EndLine read the bound stays inside the request:
    the same start, an end no later than the one asked for; an invalid
    request gets no fields (nothing to narrow)."""
    if _range_style(tool_input):
        asked = _requested_range(tool_input)
        if asked is None:
            return {}
        start, end = asked
        last = start + lines - 1
        return {"StartLine": start, "EndLine": last if end is None else min(last, end)}
    return {"limit": lines}


def _media_read(
    path_str: str,
    workspace_root: str | None,
    policy: dict[str, Any],
    tool_input: dict[str, Any] | None,
    path_key: str | None,
    viewer: str = "Read",
) -> dict[str, Any] | None:
    """The read guard's decision for an image, video or audio file, or None.

    Defaults (``[media]`` in ctx.toml): a large displayable image is allowed
    unchanged with a note (``image_read = "advise"``) or, opted in, redirected
    to a gridded overview (``"redirect"``); video and audio are denied with the
    exact ``ctx view`` command (``video_read = "steer"``). Only for the hosts
    in ``mediaread.HOSTS``; everything else keeps its behavior. Fail-open by
    contract: any error returns None and the read proceeds down the ordinary
    path, recorded in the coverage ledger as ``media:error``.
    """
    flavor = str(policy.get("_flavor") or "")
    if flavor not in _MEDIA_HOSTS or not workspace_root:
        return None
    try:
        return _media_read_inner(path_str, workspace_root, policy, tool_input,
                                 path_key, viewer, flavor)
    except Exception:
        policy["_media_note"] = "media:error"
        return None


_HINTS_FILE = "media-hints.json"
_HINTS_MAX = 512
_HINT_SESSIONS = 16


def _hint_state(ws_root: str, session: str, key: str, mark: str | None = None) -> str:
    """Per-session state of one file's video hint: "" (never given),
    "pending" (put in an ask reason, which the model may never see) or
    "delivered". With ``mark``, records it. Fail-open: "" on any error, so a
    broken ledger can only repeat a hint, never suppress one wrongly."""
    try:
        path = session_reads_dir(ws_root, _HINTS_FILE)
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
            if not isinstance(doc, dict):
                doc = {}
        except (OSError, ValueError):
            doc = {}
        sid = _safe_id(session, 64)
        rows = doc.get(sid) if isinstance(doc.get(sid), dict) else {}
        if mark is None:
            return str(rows.get(key, ""))
        rows[key] = mark
        # Every recent session keeps its own rows (interleaved sessions must not
        # erase each other's "delivered"); bounded per session and in sessions.
        doc.pop(sid, None)
        doc[sid] = dict(list(rows.items())[-_HINTS_MAX:])
        doc = dict(list(doc.items())[-_HINT_SESSIONS:])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        os.replace(tmp, path)
        return mark
    except Exception:
        return ""


def _media_shell_hint(command: str, cwd: str | None, workspace_root: str | None,
                      policy: dict[str, Any]) -> tuple[str, str] | None:
    """``(hint, key)`` naming `ctx view` for the first video or audio file a
    video tool (ffmpeg/ffprobe/ffplay, as the PROGRAM) is given, or None.

    Limits (stated, not solved): a video that exists and is only the OUTPUT
    (``ffmpeg -i in.png v.mp4``) also gets the hint; ``sudo -u USER ffmpeg``
    and commands inside ``if``/``for``/``while`` bodies are not recognised.

    Same gates as a media read (host, ``video_read = "steer"``, inside the
    workspace, not secret, not .ctxignore'd, not a symlink, a header that
    sniffs as a container ``ctx view`` reads), plus: ``ctx view`` can
    actually produce something here (the engines it needs are installed)."""
    flavor = str(policy.get("_flavor") or "")
    if (flavor not in _MEDIA_HOSTS or not workspace_root
            or str(policy.get("media_video_read", "steer")) != "steer"):
        return None
    from ctx import mediaread as mr

    for path in mr.video_tool_args(command, cwd or workspace_root)[:16]:
        if _is_secret_path(path, workspace_root) or _path_outside(path, workspace_root):
            continue
        root = mr.ctx_root(workspace_root)
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        if rel.startswith("..") or mr.policy_excluded(root, rel):
            continue
        got = mr.read_head(path, 4096)
        if got is None:
            continue
        from ctx.binfmt import sniff_format

        fmt = sniff_format(got[0][:1024])
        kind = ("video" if fmt in ("mp4", "mov", "mkv", "webm", "avi")
                else "audio" if fmt in ("mp3", "wav", "flac", "ogg", "m4a") else None)
        if kind is None or mr.missing_engines(kind):
            continue
        target, _exact = mr.command_target(rel)
        import hashlib

        return mr.shell_hint(target, kind), hashlib.sha256(rel.encode()).hexdigest()[:16]
    return None


def _media_post_hint(payload: dict[str, Any], flavor: str) -> str | None:
    """PostToolUse half of the video hint: a call whose PreToolUse put the
    hint only in an ask reason (shown to the user, not the model) ran, so the
    model gets it now, as context, once."""
    if flavor not in _MEDIA_HOSTS:
        return None
    command = _tool_command(payload)
    if not command or not ("ffmpeg" in command or "ffprobe" in command or "ffplay" in command):
        return None
    ws_root = _resolve_workspace_root(payload)
    if not ws_root:
        return None
    policy = _load_guard_policy(ws_root)
    policy["_flavor"] = flavor
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    cwd = (ti.get("cwd") or ti.get("Cwd")) if isinstance(ti, dict) else None
    found = _media_shell_hint(command, cwd or ws_root, ws_root, policy)
    if not found:
        return None
    hint, key = found
    session = str(payload.get("session_id") or payload.get("conversation_id") or "unknown")
    if _hint_state(ws_root, session, key) != "pending":
        return None
    _hint_state(ws_root, session, key, "delivered")
    return hint


def _media_decision(base: dict[str, Any], note: str, policy: dict[str, Any]) -> dict[str, Any]:
    if policy.get("_media_withheld"):
        note += ":name_withheld"
    policy["_media_note"] = note
    return base


def _media_read_inner(path_str, workspace_root, policy, tool_input, path_key, viewer, flavor):
    from ctx import mediaread as mr

    klass = mr.suffix_class(path_str)
    image_mode = str(policy.get("media_image_read", mr.DEFAULT_IMAGE_MODE))
    video_mode = str(policy.get("media_video_read", mr.DEFAULT_VIDEO_MODE))
    if klass in ("image", "still") and image_mode not in ("advise", "redirect"):
        return None
    if klass in ("video", "audio") and video_mode != "steer":
        return None
    if _LEDGER_DIR_NAME in path_str.replace("\\", "/").split("/"):
        return None  # our own derivatives (overviews, crops, sheets)
    root = mr.ctx_root(workspace_root)
    try:
        rel = os.path.relpath(path_str, root).replace(os.sep, "/")
    except ValueError:
        return None
    if rel.startswith("../") or rel == "..":
        return None
    target, exact = mr.command_target(rel)
    if not exact:
        # Any name is handled; one that cannot be shown safely is not
        # printed (the command names PATH and says what PATH stands for).
        policy["_media_withheld"] = True
    if mr.policy_excluded(root, rel):
        policy["_media_note"] = "media:excluded"
        return None
    got = mr.read_head(path_str)
    if got is None:
        return None  # missing, a symlink, not a regular file: the ordinary path decides
    head, size = got
    allow: dict[str, Any] = dict(DECISION_ALLOW)

    if klass in ("video", "audio"):
        from ctx.binfmt import sniff_format  # rare path; agrees with ctx view by construction

        fmt = sniff_format(head[:1024])
        kind = {"mp4": "video", "mov": "video", "mkv": "video", "webm": "video",
                "avi": "video", "mp3": "audio", "wav": "audio", "flac": "audio",
                "ogg": "audio", "m4a": "audio"}.get(fmt)
        if kind is None:
            return None  # the bytes are not a container ctx view would read
        if fmt in ("mp4", "mov") and klass == "audio":
            kind = "audio"
        return _media_decision(_deny(mr.steer_reason(target, fmt, kind, viewer=viewer)),
                               f"media:steer_{kind}", policy)

    if klass == "still":
        from ctx.binfmt import sniff_format

        fmt = sniff_format(head[:1024])
        if fmt not in ("bmp", "tiff", "ico") or not mr.has_pillow():
            return None
        allow["context"] = mr.convert_note(target, fmt, mr.dims(fmt, head), viewer=viewer)
        return _media_decision(allow, "media:advise_convert", policy)

    fmt = mr.sniff_still(head)
    if fmt is None:
        return None  # not actually an image: the text path decides
    wh = mr.dims(fmt, head)
    if wh is None:
        return _media_decision(allow, "media:unknown_size", policy)
    w, h = wh
    if not mr.host_downscales(w, h):
        # Small enough that the host sends every pixel: neither an overview nor
        # a crop would show more, so nothing is added.
        return _media_decision(allow, "media:small", policy)
    pillow = mr.has_pillow()
    note = "media:advise"
    if image_mode == "redirect":
        why = ""
        if not pillow:
            why = "no_pillow"
        elif not _steering_allows(policy):
            why = "steering_deny"
        elif not path_key or not isinstance(tool_input, dict):
            why = "no_path_field"
        elif size > mr.REDIRECT_MAX_BYTES or w * h > mr.REDIRECT_MAX_PIXELS:
            why = "too_large"
        elif flavor == "claude-code" and mr.read_rules_present(root):
            # The user has Read deny/ask rules: a redirect must not route a
            # read around them (see _to_claude_code_schema: no approval is
            # given, and the host checks rules against the NEW path).
            why = "read_rules"
        if not why:
            facts, why = mr.make_overview(
                root, rel, int(policy.get("media_redirect_budget_ms",
                                          mr.DEFAULT_REDIRECT_BUDGET_MS)))
            if facts is not None:
                d = facts["derived"]
                meta = d.get("meta") or {}
                rows, cols = int(meta.get("rows") or 0), int(meta.get("cols") or 0)
                if rows and cols:
                    out = dict(DECISION_ALLOW)
                    out["_no_approve"] = True
                    out["_rewrite"] = {
                        "fields": {path_key: os.path.join(root, d["path"])},
                        "reason": "CTX_MEDIA: read redirected to a reduced overview "
                                  "([media] image_read = \"redirect\")",
                    }
                    out["context"] = mr.redirect_note(
                        target, w, h, int(d["width"]), int(d["height"]), rows, cols,
                        host=flavor, viewer=viewer)
                    return _media_decision(out, "media:redirect", policy)
                why = "no_grid"
        note = f"media:advise_fallback_{why}"
    allow["context"] = mr.advise_note(target, fmt, w, h, host=flavor, pillow=pillow,
                                      viewer=viewer)
    return _media_decision(allow, note, policy)


def classify_read(
    path_str: str,
    workspace_root: str | None,
    policy: dict[str, Any],
    session_id: str = "unknown",
    tool_input: dict[str, Any] | None = None,
    path_key: str | None = None,
) -> dict[str, str]:
    if workspace_root and not os.path.isabs(path_str):
        path_str = os.path.join(workspace_root, path_str)  # fix: resolve relative paths against workspace_root, not process CWD
    path_class = _read_path_class(path_str, workspace_root, policy.get("_trusted"))
    if path_class == "secret":
        return _force_ask(
            "CTX_CONTEXT_GUARD: secret-bearing path. Reading it requires an explicit "
            "user-visible permission step; it is excluded from automatic capture."
        )
    if path_class == "outside":
        return _force_ask(_OUTSIDE_READ_REASON)
    if path_class == "not_file":
        return _force_ask(_NOT_FILE_READ_REASON)
    if os.path.basename(path_str) in _passthrough_filenames():
        return dict(DECISION_ALLOW)
    # Media reads (ctx.mediaread). Only past the secret and workspace checks
    # above, so a media decision can never reach a file the guard refuses;
    # decided from the suffix alone before any system call, so a source-file
    # read pays one string lookup. None means "not a media decision": the
    # read continues down the ordinary path exactly as before.
    if _maybe_media(path_str):
        media = _media_read(path_str, workspace_root, policy, tool_input, path_key)
        if media is not None:
            return media
    try:
        size = os.stat(path_str).st_size
    except OSError:
        return dict(DECISION_ALLOW)  # nonexistent/new file: let the tool error
    # The session ledger itself is bookkeeping, never evidence: reads of it
    # are neither counted nor pressured.
    in_ledger = _LEDGER_DIR_NAME in path_str.replace("\\", "/").split("/")
    limit = int(policy.get("max_inline_bytes", _MAX_INLINE_BYTES_DEFAULT))
    note = str(policy.get("_window_note", ""))  # window pressure, "" when idle
    max_lines = int(policy.get("max_inline_lines", _MAX_INLINE_LINES_DEFAULT))
    budget = int(
        policy.get("session_read_budget_bytes", _SESSION_READ_BUDGET_DEFAULT)
    )
    # Peek the ledger before branching. The large-file branch below returns
    # without ever consulting it, so without this the biggest reads in a
    # session are the only ones that never feel session pressure. Charging
    # zero is a read of the running total; it stays fail-open (0 on any error,
    # which _pressured_window reads as "no pressure").
    seen = 0 if in_ledger else _ledger_charge(workspace_root, session_id, 0)
    span = _range_span(tool_input)
    window = _pressured_window(max_lines, seen, budget)
    if (
        not in_ledger
        and _whole_file_read(tool_input)
        and _steering_allows(policy)
        and (
            path_str.lower().endswith(_BINARY_DOC_SUFFIXES)
            or path_str.lower().endswith(_ARCHIVE_SUFFIXES)
        )
    ):
        outline = _document_outline_for(path_str, workspace_root, size, policy, binary_only=True)
        if outline:
            return _deny(outline)
    if span is not None and span <= window:
        # A StartLine/EndLine read is bounded by its own range -- in lines.
        # That host has no output gate, so the bytes are checked here too.
        nbytes: int | None = size
        if size > limit:
            start0 = max(int(tool_input["StartLine"]) - 1, 0)
            _fit, nbytes = _range_scan(path_str, start0,
                                       int(tool_input["EndLine"]) - start0 + 1, limit)
        if nbytes is not None:
            if not in_ledger:
                _ledger_charge(workspace_root, session_id, nbytes)
            return dict(DECISION_ALLOW)
        return _range_advice(tool_input, path_str, workspace_root, size, limit, window, note)
    if size > limit and _range_style(tool_input) and _steering_allows(policy):
        if not in_ledger and _whole_file_read(tool_input):
            outline = _skeleton_outline_for(path_str, workspace_root, size,
                                            "view_file with StartLine and EndLine",
                                            policy=policy)
            if not outline:
                outline = _markdown_outline_for(path_str, workspace_root, size, policy,
                                                "view_file with StartLine and EndLine")
            if not outline:
                outline = _document_outline_for(path_str, workspace_root, size, policy,
                                                "view_file with StartLine and EndLine",
                                                include_plain_text=True)
            if outline:
                return _deny(outline)
        # The requested start is kept (1 for a whole-file read): serving a
        # different region than asked would be silent, since the host shows
        # the model only "Showing lines A-B of N", never the hook's reason.
        return _range_advice(dict(tool_input or {}), path_str, workspace_root,
                             size, limit, window, note)
    if size > limit:
        if not in_ledger and _whole_file_read(tool_input):
            range_hint = ("view_file with StartLine and EndLine"
                          if _range_style(tool_input) else "Read with offset and limit")
            outline = _skeleton_outline_for(
                path_str, workspace_root, size, range_hint, policy=policy)
            if not outline:
                outline = _markdown_outline_for(path_str, workspace_root, size, policy, range_hint)
            if not outline:
                outline = _document_outline_for(path_str, workspace_root, size, policy, range_hint)
            if outline:
                # A deny whose reason IS the answer: the outline reaches the
                # model as the tool's text on every host, and no rewrite is
                # attached so the first-page fallback never overrides it.
                return _deny(outline)
        price = _price_note(size, workspace_root)
        decision: dict[str, Any] = _deny(
            f"CTX_CONTEXT_GUARD: file is {size} bytes{price} (> {limit} inline budget).\n"
            + _outline_hint(path_str)
            + "Use: ctx get repo:<relative-path> --lines A:B\n"
            "or:  ctx search repo:<relative-path> '<pattern>' --context 3" + note
        )
        if _steering_allows(policy):
            max_lines = _pressured_window(max_lines, seen, budget)
            decision["_rewrite"] = {
                "fields": _bound_fields(tool_input, max_lines),
                "size": size if _window_note_applies(path_str, tool_input, policy,
                                                     in_ledger) else None,
                "reason": (
                    f"CTX_CONTEXT_GUARD: file is {size} bytes{price} (> {limit} inline "
                    f"budget); bounded to the first {max_lines} lines. "
                    + _outline_hint(path_str).replace("\n", " ")
                    + "For other slices use: ctx get repo:<relative-path> --lines A:B"
                    + note
                ),
            }
            if not in_ledger:
                # A rewritten read still lands ~max_inline_bytes of content.
                _ledger_charge(workspace_root, session_id, limit)
        return decision
    if in_ledger:
        return dict(DECISION_ALLOW)
    total = _ledger_charge(workspace_root, session_id, size)
    if total > budget:
        reason = _read_budget_reason(total) + note
        if _steering_allows(policy):
            pressured: dict[str, Any] = dict(DECISION_ALLOW)
            pressured["_rewrite"] = {
                "fields": _bound_fields(tool_input, _pressured_window(max_lines, total, budget)),
                "size": size if _window_note_applies(path_str, tool_input, policy,
                                                     in_ledger) else None,
                "reason": reason,
            }
            return pressured
        return _deny(reason)
    return dict(DECISION_ALLOW)


# The workspace root for the decision currently being built. classify() is the
# only writer and runs once per hook invocation, so this is a hand-off between
# two functions in one call, not shared mutable state across calls.
_APPLY_ROOT: Any = _ThreadLocalDict()


#: Rewrite fields that are upper bounds on a result (Read `limit`, Grep
#: `head_limit`). The caller's own smaller value is kept.
_CAP_FIELDS = frozenset({"limit", "head_limit"})


#: Suffixes the host does not read as lines of text (images, video, audio,
#: documents, notebooks, archives and other binaries): a line-window note
#: about them would be false, so none is attached.
_NOT_LINE_TEXT = _MEDIA_SUFFIXES | frozenset({
    "heic", "heif", "avif", "pdf", "ipynb", "zip", "gz", "tgz", "bz2", "xz", "zst", "7z",
    "tar", "jar", "whl", "exe", "dll", "so", "dylib", "bin", "class", "o", "a", "wasm",
    "sqlite", "sqlite3", "db", "pyc",
    "docx", "xlsx", "xlsm", "pptx", "odt", "ods", "odp", "epub"})


def _window_note_applies(path_str: str, tool_input: dict[str, Any] | None,
                         policy: dict[str, Any], in_ledger: bool) -> bool:
    """Only for what the hook knows is a plain text read on a host whose read
    tool and parameters are established: Claude Code's ``Read`` with
    ``offset``/``limit`` (observed live, 2.1.322). Never for ctx's own
    session files, a ``pages`` read, or a suffix the host does not read as
    text lines. Decided from the name and the input alone: no extra read."""
    if policy.get("_flavor") != "claude-code" or policy.get("_read_tool") != "Read":
        return False
    if in_ledger or not isinstance(tool_input, dict) or "pages" in tool_input:
        return False
    dot = path_str.rfind(".")
    suffix = path_str[dot + 1:].lower() if dot >= 0 and "/" not in path_str[dot:] else ""
    return suffix not in _NOT_LINE_TEXT


def _window_note(updated: dict[str, Any], size: Any) -> str | None:
    """What the guard asked the host for, for the model: one line built only
    from integers the guard already holds (the stat size, the offset and
    limit it is about to send), never from the file's name or bytes, so
    neither can shape it, and no extra read is made to produce it. Whether the
    file continues past the window is not known without reading it, so the
    note says how to tell and how to continue, and claims nothing more."""
    limit = updated.get("limit")
    if (not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0
            or not isinstance(size, int) or isinstance(size, bool) or size < 0):
        return None
    off = updated.get("offset")
    start = off if isinstance(off, int) and not isinstance(off, bool) and off > 0 else 1
    end = start + limit - 1
    return (f"CTX_CONTEXT_GUARD: the guard limited this Read to at most {limit} lines "
            f"starting at line {start} (the file is {size:,} bytes). If the result ends "
            f"at line {end}, the file may continue: Read it again with offset={end + 1} "
            f"limit={limit}, or search it for what you need.")


def _apply_rewrite(
    decision: dict[str, Any],
    tool_input: dict[str, Any],
    command_key: str | None = None,
) -> dict[str, Any]:
    """Convert the layer-1 ``_rewrite`` hint into the public ``rewrite``
    field, preserving the original tool_input key names and every unrelated
    field (description, timeout, …) untouched in ``updatedInput``.

    A hint may also carry ``timeout`` (Claude Code's Bash, milliseconds),
    alone or beside ``command``. It only ever RAISES the call's timeout
    (:func:`_raises_host_timeout`): it is not a cap and never goes through
    the ``_CAP_FIELDS`` narrowing below. A hint whose only change is a
    timeout the call already meets produces no rewrite at all."""
    _decay_taught_reason(decision, _APPLY_ROOT.get("root"))
    decision.pop("_safety", None)
    hint = decision.pop("_rewrite", None)
    if not hint:
        return decision
    updated = dict(tool_input)
    raise_to = hint.get("timeout")
    raises = isinstance(raise_to, int) and _raises_host_timeout(tool_input.get("timeout"), raise_to)
    if "command" in hint:
        if not command_key:
            return decision  # no command field to substitute: keep plain decision
        updated[command_key] = hint["command"]
    elif "timeout" in hint and "fields" not in hint:
        if not raises:
            return decision  # nothing to change: the call already waits long enough
    else:
        for key, cap in hint.get("fields", {}).items():
            own = tool_input.get(key)
            if (
                key in _CAP_FIELDS
                and isinstance(own, int) and not isinstance(own, bool)
                and 0 < own <= cap
            ):
                # A cap narrows a read; it never widens one. Measured on
                # DeepSWE (cattrs, haiku): the model asked `offset=729
                # limit=10` on a 60 KB file and the large-file rewrite handed
                # it 239 lines — every targeted read became a 10 KB page,
                # 106 KB of Read results against naive's 74 KB, from the
                # guard that exists to bound them.
                continue
            updated[key] = cap
    if raises:
        updated["timeout"] = raise_to
    if hint.get("steer"):
        # A re-aimed ctx command (_wait_steer): the gates treat it apart from
        # a capture rewrite (_claude_permission_gate).
        decision["_steer"] = "1"
    note = hint.get("context")
    if isinstance(note, str) and note and not decision.get("context"):
        # Advice that describes this rewrite (a wait steer's, the grep cap's)
        # rides as context, which Claude Code shows the model where it shows
        # no reason; `_steer_context` lets a path that withholds the rewrite
        # drop it again (_untouched, _unsteered).
        decision["context"] = note
        decision["_steer_context"] = note
    decision["rewrite"] = {"updatedInput": updated, "reason": hint["reason"]}
    if updated.get("limit") != tool_input.get("limit") and not decision.get("context"):
        # A read the guard just narrowed must SAY so to the model. The reason
        # above travels as permissionDecisionReason, which Claude Code shows
        # the user but not the model on an allow: measured live (2.1.322,
        # haiku, an @-mentioned 58 KB log routed through Read), the model got
        # the first 240 lines with no sign of more and answered "No ERROR line
        # exists" about a file whose line 902 was the ERROR.
        note = _window_note(updated, hint.get("size"))
        if note:
            decision["context"] = note
    if "fields" in hint:
        # Hosts that cannot substitute input name these in their deny instead.
        decision["rewrite"]["fields"] = dict(hint["fields"])
    if "command" in hint:
        # Carried for hosts that cannot substitute input and have to name the
        # contained command in a deny reason instead (see _to_antigravity_schema).
        decision["rewrite"]["command"] = hint["command"]
    return decision


# ---------------------------------------------------------------- wait steering
# Cache-aware waiting (docs/WAITING.md, A-HOOK-7). A blocking call that runs
# past the prompt cache's lifetime leaves the agent's next request cold, and
# a `sleep N; ctx job <id>` loop pays one request per look. The guard aims
# both at one bounded wait: a long-runner it already captures backgrounds
# after the slice (`ctx run --bg-after P`), ctx's own waits stay within the
# slice, and a poll loop becomes `ctx job <id> --wait`. Only Claude Code's
# Bash has a known timeout field; other hosts get the command changes only.

#: ``[jobs] wait_slice_s`` from the environment; it wins over ctx.toml, as in
#: ctx.config._jobs_policy (ctx.config.JOB_WAIT_SLICE_ENV).
_JOB_WAIT_SLICE_ENV = "CTX_JOB_WAIT_SLICE_S"
#: ctx.config.MIN_WAIT_SLICE_S restated: ctx.config imports dataclasses, which
#: the hot path may not (tests/test_hook_wait_steering.py pins them equal).
_MIN_WAIT_SLICE_S = 30
#: Claude Code's Bash ``timeout`` (milliseconds): its default and its maximum.
_CC_BASH_DEFAULT_TIMEOUT_MS = 120_000
_CC_BASH_MAX_TIMEOUT_MS = 600_000
#: The host timeout is set this far above a bounded wait or a --bg-after
#: window, so the host cannot stop the call before ctx returns or backgrounds.
_HOST_TIMEOUT_MARGIN_S = 30
#: A --bg-after window stays this far under a call's own timeout, and no shorter
#: than the floor.
_OWN_TIMEOUT_MARGIN_S = 15
_MIN_PATIENCE_S = 5
#: The longest bound one Claude Code Bash call can hold (its maximum timeout,
#: less the margin).
_CC_BASH_MAX_BOUND_S = _CC_BASH_MAX_TIMEOUT_MS // 1000 - _HOST_TIMEOUT_MARGIN_S
#: Plain status polls per (session, job) since the job's last wait.
_JOB_POLLS_FILE = "job-polls.json"
_JOB_POLLS_MAX = 64
_JOB_POLLS_READ_CAP = 65536
#: A job id as `ctx job` accepts it (ctx.jobs.resolve_job_id).
_JOB_ID_RE = re.compile(r"(?:job:)?[0-9a-fA-F]{6,12}")
#: One `sleep` operand: a number with an optional unit.
_SLEEP_ARG_RE = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)[smhd]?")
#: `ctx job` flags this steering reads; any other flag leaves the call alone.
_JOB_BOOL_FLAGS = frozenset({"--wait", "--kill", "--announce", "--done-only"})
_JOB_VALUE_FLAGS = frozenset({"--tail", "--timeout", "--match", "--until", "--stall"})
#: What makes a `ctx job` call a wait (--match/--until/--stall/--done-only imply --wait).
_JOB_WAIT_BOOLS = frozenset({"--wait", "--done-only"})
_JOB_WAIT_VALUES = frozenset({"--match", "--until", "--stall"})
#: The capture rewrite (_capture_command without --bg) a long-runner can carry.
_CAPTURE_PREFIX = "ctx run" + _REWRITE_FLAGS + " --shell -- "
#: Programs that run long whatever their arguments.
_LONG_RUNNER_PROGS = frozenset({
    "pytest", "py.test", "tox", "nox", "make", "ninja", "jest", "vitest", "mvn",
    "gradle", "gradlew", "bazel", "bazelisk", "xcodebuild", "sbt", "rspec",
    "phpunit", "ctest",
})
_JS_LONG = frozenset({"install", "ci", "test", "build", "run"})
_JSX_LONG = frozenset({"jest", "vitest", "playwright", "tsc"})
#: Programs that run long with one of these subcommands.
_LONG_RUNNER_SUBS: dict[str, frozenset[str]] = {
    "cargo": frozenset({"build", "test", "run", "bench", "check", "clippy", "nextest"}),
    "go": frozenset({"build", "test"}),
    "npm": _JS_LONG, "pnpm": _JS_LONG, "yarn": _JS_LONG, "bun": _JS_LONG,
    "npx": _JSX_LONG, "pnpx": _JSX_LONG, "bunx": _JSX_LONG,
    "pip": frozenset({"install"}), "pip3": frozenset({"install"}),
    "poetry": frozenset({"install"}),
    "terraform": frozenset({"plan", "apply"}),
    "dotnet": frozenset({"build", "test"}),
    "swift": frozenset({"build", "test"}),
    "mix": frozenset({"test"}),
}
#: Flags that make any of these programs print and exit (help, a version,
#: a dry run): such a call is short, so it is not backgrounded.
_INFO_FLAGS = frozenset({"-h", "--help", "-help", "--version", "-version", "--dry-run"})
_PYTEST_INFO = frozenset({"-V", "--co", "--collect-only", "--fixtures", "--markers"})
#: Per program: flags that make a call informational or a dry run (`make -n`
#: prints the commands without running them, `go test -list` lists tests,
#: `pytest --co` collects without running). Not every program's: `-v` is a
#: version only where listed (pytest's `-v` is verbose), and `-n` is a dry
#: run only for make, ninja and go (pytest's `-n` is xdist).
_INFO_BY_PROG: dict[str, frozenset[str]] = {
    "make": frozenset({"-v", "-n", "--dry-run", "--just-print", "--recon", "-q", "--question"}),
    "ninja": frozenset({"-n", "-t"}),
    "go": frozenset({"-n", "-list"}),
    "pytest": _PYTEST_INFO, "py.test": _PYTEST_INFO,
    "mvn": frozenset({"-v"}),
    "gradle": frozenset({"-v", "-m", "--dry-run"}),
    "gradlew": frozenset({"-v", "-m", "--dry-run"}),
    "jest": frozenset({"-v", "--listTests", "--showConfig"}),
    "vitest": frozenset({"-v"}),
    "npx": frozenset({"-v"}), "pnpx": frozenset({"-v"}), "bunx": frozenset({"-v"}),
    "tox": frozenset({"-l", "-a", "--listenvs", "--listenvs-all", "--showconfig"}),
    "nox": frozenset({"-l", "--list", "--list-sessions"}),
    "ctest": frozenset({"-N", "--show-only"}),
    "phpunit": frozenset({"--list-tests", "--list-tests-xml", "--list-groups", "--list-suites",
                          "--list-test-files"}),
    "xcodebuild": frozenset({"-list", "-showsdks", "-showBuildSettings", "-showdestinations",
                             "-showTestPlans", "-usage"}),
}
#: Per program: subcommands or targets that only print help, a version or a
#: listing (every one named must be such; `mvn help:<goal>` too).
_INFO_SUBS: dict[str, frozenset[str]] = {
    "bazel": frozenset({"version", "info", "help"}),
    "bazelisk": frozenset({"version", "info", "help"}),
    "gradle": frozenset({"tasks", "help", "projects", "properties"}),
    "gradlew": frozenset({"tasks", "help", "projects", "properties"}),
    "make": frozenset({"help"}),
}


def _info_sub(prog: str, args: list[str]) -> bool:
    """Are the call's subcommands or targets all listings (``bazel
    version``, ``gradle tasks``, ``make help``, ``mvn help:describe``)?"""
    words = [a for a in args if not a.startswith("-")]
    if "--" in args or not words:
        return False
    if prog == "mvn":
        return all(w.startswith("help:") for w in words)
    known = _INFO_SUBS.get(prog)
    return known is not None and all(w in known for w in words)
#: `npm run` and the like with no script name list the scripts and exit.
_JS_RUNNERS = frozenset({"npm", "pnpm", "yarn", "bun"})
#: Their subcommands for which ``--dry-run`` is read as a dry run (bun's is
#: one; pnpm refuses the flag; npm's still runs the project's own install
#: scripts). Any other runs a script (`npm test`, `yarn build`, `bun run x`)
#: whatever it says: npm applies ``--dry-run`` to installs only, and pnpm,
#: yarn and bun pass it on to the script. yarn reads it for no subcommand:
#: yarn 1 ignores it, so `yarn install --dry-run` is a real install.
_JS_DRY_RUN_SUBS = frozenset({"install", "ci"})


def _informational(prog: str, args: list[str], *, dry_run: bool = True) -> bool:
    """Does ``prog args`` only print help, a version, a listing or a dry run?
    Arguments after ``--`` belong to something else and are not read.
    ``dry_run`` False: ``--dry-run`` is not read as one (a script runs)."""
    extra = _INFO_BY_PROG.get(prog, frozenset())
    for tok in args:
        if tok == "--":
            return False
        if tok == "--dry-run" and not dry_run:
            continue
        if tok in _INFO_FLAGS or tok.partition("=")[0] in extra:
            return True
    return False


#: Options that take a value before the subcommand (skipped to find it).
_SUB_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "cargo": frozenset({"--manifest-path", "-C", "-Z", "--config", "--color"}),
    "go": frozenset({"-C"}),
    "npm": frozenset({"--prefix", "-w", "--workspace"}),
    "pnpm": frozenset({"-C", "--dir", "--filter", "-F"}),
    "yarn": frozenset({"--cwd"}),
    "bun": frozenset({"--cwd"}),
    "docker": frozenset({"-H", "--host", "--context", "-c", "--config", "--log-level",
                         "-f", "--file", "-p", "--project-name", "--profile",
                         "--env-file", "--project-directory"}),
    "uv": frozenset({"--directory", "--project", "--with", "--python", "-p",
                     "--package", "--group", "--extra"}),
    "poetry": frozenset({"-C", "--directory"}),
    "bundle": frozenset(),
}


def _clamp_wait_slice(value: Any) -> int | None:
    """:func:`ctx.config.clamp_wait_slice`, stdlib only: 0 (no slice) or
    30..3540 seconds; None when ``value`` is not a number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    if f <= 0:
        return 0
    return max(_MIN_WAIT_SLICE_S, min(int(min(f, _MAX_WAIT_SLICE_S)), _MAX_WAIT_SLICE_S))


def _job_wait_slice(policy: dict[str, Any]) -> int:
    """The wait slice in force: ``CTX_JOB_WAIT_SLICE_S`` when it is a number,
    else ``[jobs] wait_slice_s`` (default 240). 0 turns the steering off."""
    env = os.environ.get(_JOB_WAIT_SLICE_ENV, "").strip()
    if env:
        got = _clamp_wait_slice(env)
        if got is not None:
            return got
    got = _clamp_wait_slice(policy.get("job_wait_slice_s", _WAIT_SLICE_S))
    return _WAIT_SLICE_S if got is None else got


def _subcommand(prog: str, rest: list[str]) -> tuple[str, list[str]]:
    """The first word of ``rest`` that is not an option (nor the value of one
    this table knows, nor cargo's ``+toolchain``), and what follows it."""
    takes_value = _SUB_VALUE_FLAGS.get(prog, frozenset())
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok.startswith("-"):
            i += 2 if tok in takes_value else 1
            continue
        if prog == "cargo" and tok.startswith("+"):
            i += 1
            continue
        return tok, rest[i + 1:]
    return "", []


def _is_long_runner(argv: list[str], _depth: int = 0) -> bool:
    """Does this one simple command run a build, a test suite or an install
    (docs/WAITING.md lists them)? Wrappers (env, time, nice, …) are looked
    through; ``sh -c`` is not. A miss only means the old behaviour."""
    argv = _unwrap(argv)
    if not argv or _depth > 2:
        return False
    prog = os.path.basename(argv[0])
    rest = argv[1:]
    if prog in _LONG_RUNNER_PROGS:
        return not _informational(prog, rest) and not _info_sub(prog, rest)
    if _PY_PROG_RE.match(prog):
        for i, tok in enumerate(rest):
            if tok == "-m":
                return (rest[i + 1:i + 2] in (["pytest"], ["py.test"])
                        and not _informational("pytest", rest[i + 2:]))
            if not tok.startswith("-"):
                return False
        return False
    if prog == "cmake":
        return "--build" in rest and not _informational(prog, rest)
    sub, after = _subcommand(prog, rest)
    if prog in _LONG_RUNNER_SUBS:
        dry_run = prog not in _JS_RUNNERS or (prog != "yarn" and sub in _JS_DRY_RUN_SUBS)
        if sub not in _LONG_RUNNER_SUBS[prog] or _informational(prog, rest, dry_run=dry_run):
            return False
        if prog in _JS_RUNNERS and sub == "run":
            return bool(_subcommand(prog, after)[0])  # no script: it lists them
        if prog in ("npx", "pnpx", "bunx"):
            return not _informational(sub, after)
        return True
    if _informational(prog, rest):
        return False
    if prog == "docker":
        if sub == "build":
            return True
        return sub == "compose" and _subcommand(prog, after)[0] in ("up", "build")
    if prog == "uv":
        if sub == "sync":
            return True
        if sub == "pip":
            return _subcommand(prog, after)[0] == "install"
        if sub == "run":
            nxt, tail = _subcommand(prog, after)
            return bool(nxt) and _is_long_runner([nxt, *tail], _depth + 1)
        return False
    if prog == "bundle" and sub == "exec":
        return _is_long_runner(after, _depth + 1)
    return False


def _runs_long(command: str) -> bool:
    """Does any simple command of ``command`` (its ``&&``/``;``/``|`` parts,
    ctx.shsplit) run a long-runner? Unsplittable text: no (the old behaviour)."""
    from ctx.shsplit import split_segments

    segments = split_segments(command.strip())
    for seg in (segments or [])[:32]:
        try:
            argv = shlex.split(seg)
        except ValueError:
            continue
        if _is_long_runner(argv):
            return True
    return False


def _own_timeout_ms(tool_input: dict[str, Any]) -> int | None:
    """The call's own Claude Code Bash ``timeout`` (ms), or None if it set
    none (or something that is not a positive number)."""
    own = tool_input.get("timeout")
    if isinstance(own, bool) or not isinstance(own, (int, float)):
        return None
    if not math.isfinite(own) or own <= 0:
        return None
    return int(own)


def _raises_host_timeout(own: Any, want: int) -> bool:
    """Would ``want`` (ms) RAISE the call's timeout? Measured against its own
    value, else Claude Code's default: a hint never lowers either."""
    current = _CC_BASH_DEFAULT_TIMEOUT_MS
    if not isinstance(own, bool) and isinstance(own, (int, float)) and math.isfinite(own) and own > 0:
        current = own
    return want > current


def _host_field_ms(bound_s: float) -> int:
    """The timeout (ms) that outlasts a call bounded at ``bound_s`` seconds."""
    return min(_CC_BASH_MAX_TIMEOUT_MS,
               (math.ceil(max(0.0, bound_s)) + _HOST_TIMEOUT_MARGIN_S) * 1000)


def _patience(slice_s: int, claude: bool, own_ms: int | None) -> int | None:
    """P, the --bg-after window: the slice; on Claude Code no longer than its
    maximum timeout allows, and with the call's own timeout, 15 s under it,
    so the host never stops the call before ctx backgrounds it. None when
    that leaves less than 5 s (a call timeout under 20 s): the call is
    then not backgrounded at all, as a window the host's timeout cuts short
    would leave a job whose handle was never printed."""
    p = slice_s
    if claude:
        p = min(p, _CC_BASH_MAX_BOUND_S)
        if own_ms is not None:
            p = min(p, own_ms // 1000 - _OWN_TIMEOUT_MARGIN_S)
            if p < _MIN_PATIENCE_S:
                return None
    return p


def _steer_hint(reason: str, *, command: str | None = None, timeout_ms: int | None = None,
                context: bool = False) -> dict[str, Any]:
    """A ``_rewrite`` hint for a re-aimed ctx command. Every part of the
    reason is bounded (a job id by its grammar, numbers as formatted), so it
    stays within 240 characters (tests/test_hook_wait_steering.py)."""
    hint: dict[str, Any] = {"reason": reason, "steer": True}
    if command is not None:
        hint["command"] = command
    if timeout_ms is not None:
        hint["timeout"] = timeout_ms
    if context:
        hint["context"] = reason
    return hint


def _steer_capture(decision: dict[str, Any], command: str, patience: int,
                   claude: bool, own_ms: int | None) -> None:
    """(a, b) A capture rewrite of a long-runner backgrounds after P seconds,
    and on Claude Code a call with no timeout of its own gets one above P."""
    rw = decision.get("_rewrite")
    if not (isinstance(rw, dict) and isinstance(rw.get("command"), str)
            and rw["command"].startswith(_CAPTURE_PREFIX) and _runs_long(command)):
        return
    rw["command"] = f"ctx run --bg-after {patience}" + rw["command"][len("ctx run"):]
    if claude and own_ms is None:
        rw["timeout"] = _host_field_ms(patience)


#: Programs that talk to a person, and subcommands that do. ``ctx run`` gives a
#: command no input, so a line that names one runs as typed once approved.
_PROMPTING_WORDS = _NO_REWRITE_PROGS | frozenset({
    "sudo", "doas", "su", "passwd", "sftp", "ftp", "telnet", "tmux", "screen", "gdb", "lldb",
    "psql", "mysql", "sqlite3", "redis-cli", "mongosh", "read", "select", "ctx",
    "login", "auth", "init", "configure", "attach"})
#: Package managers that ask before installing, unless told yes.
_ASKS_FIRST = frozenset({"apt", "apt-get", "aptitude", "dnf", "yum", "zypper"})
_ASSUME_YES_RE = re.compile(r"^(?:-[A-Za-z]*y[A-Za-z]*|--yes|--assume-?yes|-qq)$")


def _may_prompt(command: str) -> bool:
    """Might this line want keyboard input? Read generously: a word that is
    one of :data:`_PROMPTING_WORDS` anywhere counts, as does a line that does
    not split. ``./configure`` is a script, not a ``configure`` subcommand."""
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        words = list(lex)
    except ValueError:
        return True
    if any((w if w.endswith("configure") else os.path.basename(w)) in _PROMPTING_WORDS
           for w in words):
        return True
    if any(w in ("-i", "--interactive", "-it", "-ti") for w in words):
        return True
    return (any(os.path.basename(w) in _ASKS_FIRST for w in words)
            and not any(_ASSUME_YES_RE.match(w) for w in words))


def _attach_ask_capture(decision: dict[str, Any], command: str, policy: dict[str, Any],
                        tool_input: dict[str, Any]) -> None:
    """Give an ask that is only about output size (``_volume_ask``) the
    capture that answers it, as ``_ask_capture``. The question is still put
    to the user; only what runs once they say yes changes. Antigravity alone
    reads the key (:func:`_agy_ask_overwrite`): the call used to run raw
    there, and that host has no way to shrink an output afterwards.

    A line that may want input runs as typed (:func:`_may_prompt`), and so
    does one whose wait ctx cannot background: with no slice, or with a
    timeout of the call's own, ``ctx run`` could stop a command that the
    host would have let finish."""
    base = decision.get("_base")
    if isinstance(base, dict):
        base.pop("_volume_ask", None)
    if not decision.pop("_volume_ask", False):
        return
    if (decision.get("decision") != "force_ask" or str(policy.get("_flavor") or "") != "antigravity"
            or not _steering_allows(policy) or tool_input.get("timeout") is not None):
        return
    slice_s = _job_wait_slice(policy)
    if slice_s <= 0 or _may_prompt(command):
        return
    try:
        forever = _follows_forever(_unwrap(shlex.split(command)))
    except ValueError:
        return
    decision["_ask_capture"] = _capture_command(
        command, " --bg" if forever else f" --bg-after {slice_s}")


def _ctx_call(command: str, cwd: str | None, verb: str) -> tuple[list[str], list[str]] | None:
    """``(raw words, words)`` of exactly one plain ``ctx <verb> …`` call
    (:func:`_ctx_words`, :func:`_is_ctx_invocation`), else None. The raw
    words keep the caller's quoting, so a changed call re-joins them."""
    text = command.strip(" \t")
    words = _ctx_words(text)
    if not words or len(words) < 3 or words[1] != verb or not _is_ctx_invocation(text, cwd):
        return None
    raw = [m.group(1) for m in _WORD_RE.finditer(text)]
    if len(raw) != len(words):
        return None
    return raw, words


def _job_args(words: list[str]) -> dict[str, Any] | None:
    """The flags and the one job id of ``ctx job <id> …``; None for anything
    this steering does not read (another flag, an abbreviation, two ids)."""
    out: dict[str, Any] = {"id": None, "at": 0, "flags": set(), "values": {}, "value_at": {}}
    i = 2
    while i < len(words):
        w = words[i]
        if w.startswith("--"):
            name, eq, val = w.partition("=")
            if name in _JOB_BOOL_FLAGS and not eq:
                out["flags"].add(name)
                i += 1
                continue
            if name in _JOB_VALUE_FLAGS:
                if eq:
                    out["values"][name], out["value_at"][name] = val, (i, True)
                    i += 1
                    continue
                if i + 1 >= len(words):
                    return None
                out["values"][name], out["value_at"][name] = words[i + 1], (i + 1, False)
                i += 2
                continue
            return None
        if w.startswith("-") or out["id"] is not None or not _JOB_ID_RE.fullmatch(w):
            return None
        out["id"], out["at"] = w, i
        i += 1
    return out if out["id"] is not None else None


def _job_key(job_id: str) -> str:
    return job_id.lower().removeprefix("job:")


def _same_job(a: str, b: str) -> bool:
    """Can two typed job ids name one job (one is a prefix of the other)?"""
    return bool(a) and bool(b) and (a.startswith(b) or b.startswith(a))


def _job_polls(ws_root: str | None, session: str, job_id: str | None, *, reset: bool) -> int:
    """Plain status polls of ``job_id`` in this session in a row
    (``job-polls.json`` in the session directory, at most 64 entries).
    ``reset`` forgets them (a wait was issued); otherwise one more is counted
    and the new count returned. A look at another job does not break the
    run (a model may watch two jobs); ``job_id`` None forgets every count of
    the session (another shell command ran between). Fail-open: 0 on any
    error, so a broken file can only leave a poll a poll."""
    if not ws_root:
        return 0
    try:
        import stat as _stat

        path = session_reads_dir(ws_root, _JOB_POLLS_FILE)
        polls: dict[str, int] = {}
        try:
            if job_id is None and not os.path.lexists(path):
                return 0  # nothing counted anywhere: the common case, no read
            if _stat.S_ISREG(os.lstat(path).st_mode):
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                with os.fdopen(fd, "rb") as fh:
                    blob = fh.read(_JOB_POLLS_READ_CAP + 1)
                doc = json.loads(blob.decode("utf-8")) if len(blob) <= _JOB_POLLS_READ_CAP else {}
                rows = doc.get("polls") if isinstance(doc, dict) else None
                if isinstance(rows, dict):
                    polls = {str(k): v for k, v in rows.items()
                             if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 1000}
        except (OSError, ValueError, UnicodeDecodeError):
            polls = {}
        # `ctx job` takes a unique prefix of an id, so one job can be typed
        # as abc123 and as abc123def456: an id and any prefix of it (or one it
        # is a prefix of) count as the same job, for a poll and for a reset.
        sess = _safe_id(session, 64)
        mine = [k for k in polls if k.partition(" ")[0] == sess]
        if job_id is None:
            if not mine:
                return 0  # nothing counted in this session: nothing to write
            for k in mine:
                polls.pop(k)
            count = 0
        else:
            jid = _job_key(job_id)
            key = f"{sess} {jid}"
            same = [k for k in mine if _same_job(k.partition(" ")[2], jid)]
            old = max((polls.pop(k) for k in same), default=0)
            if reset:
                if not old:
                    return 0  # nothing counted: nothing to write
                count = 0
            else:
                count = old + 1
                polls[key] = count
        polls = dict(list(polls.items())[-_JOB_POLLS_MAX:])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"schema": "ctx.job-polls/v1", "polls": polls}, fh)
        os.replace(tmp, path)
        return count
    except Exception:  # fail-open: bookkeeping; a broken counter leaves a poll a poll
        return 0


def _wait_command(raw: list[str], at: int, claude: bool, slice_s: int) -> tuple[str, int]:
    """``ctx job <id> --wait`` (the id as typed) and its bound; on Claude Code
    a slice longer than one call can hold gets an explicit --timeout."""
    cap = min(slice_s, _CC_BASH_MAX_BOUND_S) if claude else slice_s
    parts = [raw[0], "job", raw[at], "--wait"]
    if cap < slice_s:
        parts += ["--timeout", str(cap)]
    return " ".join(parts), cap


def _steer_sleep_poll(command: str, cwd: str | None, ws_root: str | None, session: str,
                      claude: bool, slice_s: int) -> dict[str, Any] | None:
    """(d) ``sleep N; ctx job <id> [--tail K]`` or ``sleep N && ctx job <id> …``
    → ``ctx job <id> --wait``. Exactly those two commands, nothing else."""
    whole = command.strip()
    try:
        chars = list(_shell_chars(whole))
    except ValueError:
        return None
    cut = None
    i = 0
    while i < len(chars):
        at, ch = chars[i]
        width = 0
        if ch == ";":
            width = 1
        elif ch == "&" and i + 1 < len(chars) and chars[i + 1] == (at + 1, "&"):
            width = 2
        if width:
            if cut is not None:
                return None
            cut = (at, at + width)
            i += width
            continue
        if ch in _SECOND_PROGRAM_CHARS or ch == "$":
            return None
        i += 1
    if cut is None:
        return None
    try:
        left = shlex.split(whole[:cut[0]])
    except ValueError:
        return None
    if (len(left) < 2 or left[0] != "sleep"
            or not all(_SLEEP_ARG_RE.fullmatch(a) for a in left[1:])):
        return None
    found = _ctx_call(whole[cut[1]:], cwd, "job")
    if found is None:
        return None
    raw, words = found
    job = _job_args(words)
    if job is None or not job["flags"] <= {"--wait"} or not set(job["values"]) <= {"--tail"}:
        return None
    _job_polls(ws_root, session, job["id"], reset=True)
    cmd, bound = _wait_command(raw, job["at"], claude, slice_s)
    reason = (f"CTX_CONTEXT_GUARD: `ctx job {job['id']} --wait` instead of sleeping and "
              f"polling: it returns when the job finishes or needs attention, at most "
              f"{bound}s a call.")
    return _steer_hint(reason, command=cmd, context=True,
                       timeout_ms=_host_field_ms(bound) if claude else None)


def _note_job_call(command: str, cwd: str | None, ws_root: str | None, session: str) -> None:
    """The poll count of a ``ctx job`` call left as typed: a wait on the job
    resets it, a plain look counts one more (what :func:`_steer_ctx_job`
    counts, without steering)."""
    found = _ctx_call(command, cwd, "job")
    if found is None:
        return
    job = _job_args(found[1])
    if job is None or job["flags"] & {"--kill", "--announce"}:
        return
    if job["flags"] & _JOB_WAIT_BOOLS or set(job["values"]) & _JOB_WAIT_VALUES:
        _job_polls(ws_root, session, job["id"], reset=True)
    elif not job["flags"] and set(job["values"]) <= {"--tail"}:
        _job_polls(ws_root, session, job["id"], reset=False)


def _steer_ctx_job(command: str, cwd: str | None, ws_root: str | None, session: str,
                   claude: bool, slice_s: int) -> dict[str, Any] | None:
    """(c, d) A ``ctx job`` wait keeps within the slice and the host timeout
    above it; the second plain status poll of a job in a row becomes a wait."""
    found = _ctx_call(command, cwd, "job")
    if found is None:
        return None
    raw, words = found
    job = _job_args(words)
    if job is None or job["flags"] & {"--kill", "--announce"}:
        return None
    jid = job["id"]
    waits = bool(job["flags"] & _JOB_WAIT_BOOLS or set(job["values"]) & _JOB_WAIT_VALUES)
    if not waits:
        if job["flags"] or not set(job["values"]) <= {"--tail"}:
            return None
        if _job_polls(ws_root, session, jid, reset=False) < 2:
            return None  # the first look stays a look
        _job_polls(ws_root, session, jid, reset=True)
        cmd, bound = _wait_command(raw, job["at"], claude, slice_s)
        reason = (f"CTX_CONTEXT_GUARD: second status poll of job {jid}: `ctx job {jid} "
                  f"--wait` returns when it finishes or needs attention, at most {bound}s "
                  f"a call, so no polling loop is needed.")
        return _steer_hint(reason, command=cmd, context=True,
                           timeout_ms=_host_field_ms(bound) if claude else None)
    _job_polls(ws_root, session, jid, reset=True)
    cap = min(slice_s, _CC_BASH_MAX_BOUND_S) if claude else slice_s
    tokens = list(raw)
    typed = job["values"].get("--timeout")
    reason = ""
    if typed is not None:
        try:
            limit = float(typed)
        except ValueError:
            return None  # ctx job rejects it itself
        if math.isnan(limit):
            return None
        if limit > cap:
            idx, inline = job["value_at"]["--timeout"]
            tokens[idx] = f"--timeout={cap}" if inline else str(cap)
            bound = float(cap)
            reason = (f"CTX_CONTEXT_GUARD: one wait is at most {cap}s (--timeout {limit:g} "
                      f"lowered) so it returns while the prompt cache is warm; run "
                      f"`ctx job {jid} --wait` again to keep waiting.")
        else:
            bound = max(0.0, limit)
    else:
        bound = slice_s
        if cap < slice_s:
            tokens += ["--timeout", str(cap)]
            bound = cap
            reason = (f"CTX_CONTEXT_GUARD: one wait is at most {cap}s here so the tool "
                      f"timeout cannot stop it first; run `ctx job {jid} --wait` again to "
                      f"keep waiting.")
    field = _host_field_ms(bound) if claude else None
    if reason:
        return _steer_hint(reason, command=" ".join(tokens), context=True, timeout_ms=field)
    if field is None:
        return None
    return _steer_hint(
        f"CTX_CONTEXT_GUARD: tool timeout raised to {field // 1000}s so the host does not "
        f"stop this wait (at most {math.ceil(bound)}s) first.", timeout_ms=field)


def _steer_ctx_run(command: str, cwd: str | None, claude: bool, patience: int,
                   own_ms: int | None) -> dict[str, Any] | None:
    """(c) A model-typed ``ctx run … -- <long-runner>`` with no --bg,
    --bg-after or --json gets ``--bg-after P``; a typed --bg-after longer
    than P is lowered to P."""
    found = _ctx_call(command, cwd, "run")
    if found is None:
        return None
    raw, words = found
    if "--" not in words[2:]:
        return None
    sep = words.index("--", 2)
    flags = words[2:sep]
    if "--bg" in flags or any(f.startswith("--j") for f in flags):
        return None  # backgrounds at once, or a JSON result a script reads
    at = None
    for i in range(2, sep):
        w = words[i]
        if w == "--bg-after":
            at = (i + 1, False)
        elif w.startswith("--bg-after="):
            at = (i, True)
        elif w.startswith("--bg"):
            return None  # an abbreviation this does not read
    tokens = list(raw)
    reason = ""
    if at is not None:
        idx, inline = at
        if idx >= sep:
            return None
        typed = words[idx].partition("=")[2] if inline else words[idx]
        try:
            window = float(typed)
        except ValueError:
            return None
        if math.isnan(window):
            return None
        bound = max(0.0, min(window, patience))
        if window > patience:
            tokens[idx] = f"--bg-after={patience}" if inline else str(patience)
            reason = (f"CTX_CONTEXT_GUARD: --bg-after {window:g} lowered to {patience}s so the "
                      f"call returns while the prompt cache is warm; then `ctx job <id> "
                      f"--wait` returns when it is done.")
    else:
        inner = words[sep + 1:]
        if "--shell" in flags and len(inner) == 1:
            long_running = _runs_long(inner[0])
        else:
            long_running = _is_long_runner(inner)
        if not long_running:
            return None
        tokens[2:2] = ["--bg-after", str(patience)]
        bound = patience
        reason = (f"CTX_CONTEXT_GUARD: long-running command: it backgrounds if still "
                  f"running after {patience}s; then `ctx job <id> --wait` returns when it "
                  f"finishes or needs attention.")
    field = _host_field_ms(bound) if claude and own_ms is None else None
    if reason:
        return _steer_hint(reason, command=" ".join(tokens), context=True, timeout_ms=field)
    if field is None:
        return None
    return _steer_hint(
        f"CTX_CONTEXT_GUARD: tool timeout raised to {field // 1000}s so the host does not "
        f"stop this call before it backgrounds after {math.ceil(bound)}s.",
        timeout_ms=field)


def _wait_steer(decision: dict[str, Any], command: str, command_key: str | None,
                tool_name: str, tool_input: dict[str, Any], policy: dict[str, Any],
                payload: dict[str, Any], ws_root: str | None,
                cwd: str | None) -> dict[str, Any]:
    """Aim long and repeated waits at one cache-aware wait (docs/WAITING.md).

    a. A long-runner the guard already captures (``ctx run --passthrough
       --shell -- …``) gets ``--bg-after P``.
    b. On Claude Code's Bash a call with no ``timeout`` of its own gets one of
       ``(P + 30) * 1000`` (at most 600000); with its own, P stays 15 s under
       it and the field is left alone, and under 20 s nothing is backgrounded.
       Another host's call that set a timeout of its own is left as typed.
    c. ctx's own commands: a ``ctx job`` wait keeps its ``--timeout`` within
       the slice and the host timeout above the wait; a ``ctx run … --
       <long-runner>`` gets ``--bg-after P``. They stay ALLOW (A-HOOK-4) and
       are re-aimed only where the host applies a rewrite of the call.
    d. ``sleep N; ctx job <id>`` and the second plain ``ctx job <id>`` in a
       row (no other shell command between, one run in the background
       included) become ``ctx job <id> --wait``.

    Never for a call with ``run_in_background: true``, under ``steering =
    "deny"``, or with ``[jobs] wait_slice_s = 0``. Fail-open: any error
    leaves the decision as classified."""
    try:
        if not isinstance(decision, dict) or not command or not _steering_allows(policy):
            return decision
        slice_s = _job_wait_slice(policy)
        if slice_s <= 0:
            return decision
        flavor = str(policy.get("_flavor") or "")
        claude = flavor == "claude-code" and tool_name == "Bash" and command_key == "command"
        session = _hook_session_id(payload)
        if _ctx_call(command, cwd, "job") is None:
            # Any other shell command, one the host runs in the background
            # too, ends a run of status polls: only the second look in a
            # row is steered into a wait.
            _job_polls(ws_root, session, None, reset=True)
        if tool_input.get("run_in_background") is True:
            _note_job_call(command, cwd, ws_root, session)  # never steered, still counted
            return decision
        if not claude and tool_input.get("timeout") is not None:
            # This host's call has a timeout of its own, in a unit and with a
            # maximum ctx does not know and cannot raise: a wait or a window
            # sized to the slice could outlast it, and the host would stop
            # the call before ctx returns. The call keeps its 1.8 behaviour,
            # but still counts as a look at, or a wait on, its job.
            _note_job_call(command, cwd, ws_root, session)
            return decision
        own_ms = _own_timeout_ms(tool_input) if claude else None
        patience = _patience(slice_s, claude, own_ms)
        if patience is not None:
            for holder in (decision, decision.get("_base")):
                if isinstance(holder, dict):
                    _steer_capture(holder, command, patience, claude, own_ms)
        if (decision.get("decision") != "allow" or "_rewrite" in decision
                or not can_rewrite_call(flavor, tool_name or None, payload)):
            return decision
        hint = _steer_sleep_poll(command, cwd, ws_root, session, claude, slice_s)
        if hint is None:
            hint = _steer_ctx_job(command, cwd, ws_root, session, claude, slice_s)
        if hint is None and patience is not None:
            hint = _steer_ctx_run(command, cwd, claude, patience, own_ms)
        if hint is not None:
            if not claude:
                hint.pop("context", None)
                hint.pop("timeout", None)
            if "command" in hint or "timeout" in hint:
                decision["_rewrite"] = hint
        return decision
    except Exception:  # fail-open: steering is advice; the classified decision stands
        return decision


def classify(
    payload: dict[str, Any], policy: dict[str, Any] | None = None
) -> dict[str, str]:
    """Classify one intercepted tool call.

    ``policy`` may be supplied by a caller that has already loaded it (the
    hook entry point does, so ``_load_guard_policy`` runs once per hook call
    instead of twice); omitted, it is loaded here exactly as before. The
    decision is a pure function of (payload, policy) either way.
    """
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "")
    tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}

    workspace_root = _resolve_workspace_root(payload)
    if policy is None:
        policy = _load_guard_policy(workspace_root)
    # The policy dict already carries computed extras (_window_note); the root
    # rides along so remediation can tell a first lesson from a repeat. Set on
    # every path, not just the load path — a caller-supplied policy needs it too.
    policy["_ws_root"] = workspace_root
    # Directories the host handed this session (tool results, scratchpad):
    # a read there is not a read outside the workspace (_read_path_class).
    # Resolved lazily, only for a path already found outside the workspace
    # (_in_trusted_dir): nothing is computed for a command that reads nothing.
    policy["_trusted"] = {"_payload": payload, "_root": workspace_root}
    _APPLY_ROOT["root"] = workspace_root

    if policy.get("mode") == "advisory":
        return dict(DECISION_ALLOW)

    # Window-pressure loop: proxy-observed window fullness tightens budgets.
    # Below threshold (or with no/broken window.json) this is a no-op and
    # every decision below is byte-identical to the unpressured guard.
    policy = _apply_window_pressure(policy, workspace_root)

    # Graduated engagement (mechanism C): count this interception and let
    # the session graduate passive→active on measured signals. The level
    # affects digest affordances, never guard decisions. Fail-open.
    try:
        from ctx.engagement import note_call

        note_call(
            workspace_root,
            mode=str(policy.get("engagement_mode", "auto")),
            activate_after_calls=int(policy.get("engagement_activate_after", 8)),
            window_pressure_pct=int(
                policy.get("window_pressure_pct", _WINDOW_PRESSURE_PCT_DEFAULT)
            ),
        )
    except Exception:
        pass

    kind = _tool_kind(tool_name, policy.get("_flavor"), payload)

    # Reflex v2 (spec3 round-2 finding): an Edit/Write disarms starvation
    # detection — run → census → edit → re-run is healthy verification, and
    # v1 counted it as starvation (6 spurious events on the referee). Pure
    # observation: always allow, never rewrite, fail-open.
    if kind == "edit":
        try:
            from ctx import reflex

            reflex.note_edit(workspace_root)
        except Exception:
            pass
        try:
            _capture_pre_edit_baselines(payload, workspace_root, policy)
        except Exception:
            pass
        try:
            from ctx import task_context

            efiles = tuple(
                str(tool_input.get(k))
                for k in ("file_path", "filePath", "path", "TargetFile", "AbsolutePath")
                if isinstance(tool_input.get(k), str) and tool_input.get(k)
            )
            if efiles:
                task_context.note_working_set(workspace_root, files=efiles)
        except (OSError, ValueError, TypeError):
            pass
        return dict(DECISION_ALLOW)

    if kind == "command":
        command = ""
        command_key = None
        for key in ("CommandLine", "command", "Command", "cmd"):
            v = tool_input.get(key)
            if isinstance(v, str):
                command, command_key = v, key
                break
        cwd = None
        for key in ("Cwd", "cwd"):
            v = tool_input.get(key)
            if isinstance(v, str) and v:
                cwd = v
                break
        if cwd is None:
            # The directory the host runs the command in (Claude Code and
            # Codex send it on the payload): a relative path names a file
            # there, so `cat ../a.txt` from a subdirectory is a workspace file.
            v = payload.get("cwd")
            if isinstance(v, str) and v and os.path.isabs(v):
                cwd = v
        from ctx.shsplit import drop_script_dir, use_script_dir

        # A script file a shell or `source` is given (`bash s.sh <<EOF`) is
        # looked up from here, so that a link to /dev/stdin is not taken
        # for one (ctx.shsplit._script_file).
        token = use_script_dir(cwd or workspace_root)
        try:
            decision = classify_command(command, policy, cwd=cwd or workspace_root)
        finally:
            drop_script_dir(token)
        # Replacement surface (docs/REPLACEMENT-SURFACE.md): when collapse is
        # enabled, a recognised navigation-loop shape — recursive grep, or a
        # whole-suite re-run after a captured failure — is transparently
        # substituted with the collapsed, addressable `ctx q` op. Delivered
        # under the tool the agent already invoked, so the cheap path is taken
        # *for* the model, not left for it to choose. Off by default; the
        # substituted op is bounded and lossless (handles page exact bytes).
        if policy.get("collapse") and _steering_allows(policy):
            try:
                from ctx import substitute

                # Both probes do I/O (a ledger scan and a repo scan) but are
                # consulted by only two of the recogniser's branches, so they
                # are handed over as thunks and evaluated only if the branch
                # that needs them is reached. Same answers, paid far less often.
                sub = substitute.collapse(
                    command,
                    failure_available=lambda: _failure_available(workspace_root),
                    symbols_resolvable=lambda: _symbols_resolvable(workspace_root))
                if sub is not None and not (
                    decision.get("decision") == "force_ask"
                    and decision.get("reason", "").startswith(
                        "CTX_CONTEXT_GUARD: secret-bearing path"
                    )
                ):  # fix: never let collapse override a secret-path force_ask
                    # Deliberately overrides a DENY as well as an allow, and
                    # that is the product: the flagship case (`grep -rn X .`)
                    # is denied by the canonical layer as unbounded, and the
                    # whole point of the replacement surface is to hand back a
                    # bounded op the agent can actually run instead of a
                    # refusal. Substituting only on allow was tried and is
                    # wrong — it would silently disable the surface on exactly
                    # the commands it exists for.
                    #
                    # What makes the override safe is not the decision it
                    # replaces but the command it installs: every Substitution
                    # emits a bounded `ctx` op, so a denied flood is replaced
                    # by something that cannot flood. That invariant is the
                    # load-bearing one, and it is pinned by test
                    # `test_every_substitution_installs_a_bounded_ctx_op`
                    # rather than left to each recogniser's good manners.
                    decision = dict(DECISION_ALLOW)
                    decision["_rewrite"] = {"command": sub.command, "reason": sub.reason}
                    _note_collapse(workspace_root, sub.shape, sub.rung)
            except Exception:
                pass
        # A recursive search for an identifier runs as itself (captured whole,
        # so the answer is the search's own); a symbol lookup is offered only
        # beside it, as the different question it is, never in its place.
        if isinstance(decision.get("_rewrite"), dict) and "command" in decision["_rewrite"]:
            try:
                from ctx.substitute import symbol_hint

                hint = symbol_hint(command)
                if hint:
                    decision["_rewrite"]["reason"] += "\n" + hint
            except Exception:
                pass
        # Eval teaching surface: a raw python heredoc / -c chain that hits
        # the guard gets the collapse move appended to its remediation (and
        # to the rewrite reason, so wrapped sessions see it too). Every
        # detected opportunity is ledgered — taught or not — as the
        # adoption denominator. Teaching-only: never auto-rewritten.
        if _eval_opportunity(command):
            taught = decision.get("decision") in ("deny", "force_ask")
            if taught:
                decision["reason"] = decision.get("reason", "") + "\n" + _EVAL_TEACH
                if "_rewrite" in decision:
                    decision["_rewrite"]["reason"] += "\n" + _EVAL_TEACH
            _note_eval_opportunity(workspace_root, taught)
        # Records-transform teaching surface (M-K3): a jq / sort|uniq -c /
        # awk-projection pipeline that hits the guard gets the ctx q records
        # move appended, and is ledgered as the adoption denominator.
        if _records_opportunity(command):
            taught = decision.get("decision") in ("deny", "force_ask")
            if taught:
                decision["reason"] = decision.get("reason", "") + "\n" + _RECORDS_TEACH
                if "_rewrite" in decision:
                    decision["_rewrite"]["reason"] += "\n" + _RECORDS_TEACH
            _note_records_opportunity(workspace_root, taught)
        # Reflex arc (docs/REFLEX.md layers 1-3): score this command against
        # the session's recorded interventions. A `ctx get`/`ctx search` on a
        # known run handle is a landing (the positive class); anything else
        # is checked for the starvation pattern (same signature re-issued
        # after its digest — the spec3 re-run loop). The result NEVER changes
        # the decision — reflexes act through rendering (`ctx run` reads the
        # densify latch), not through blocking. Fail-open by contract.
        try:
            from ctx import reflex

            handle = reflex.landing_ref(command)
            if handle:
                reflex.note_landing(workspace_root, handle)
            else:
                reflex.check_command(workspace_root, command)
        except Exception:
            pass
        # Graduated steering — the null plan. Every would-be command rewrite
        # remains shadow-recorded. The one live arm is intentionally narrow:
        # one explicit pytest node, a passive session, no prior flood for its
        # signature, rewrite steering enabled, and a dialect with fail-closed
        # PostToolUse output substitution. This is the measured small-task
        # case where ctx's capture wrapper cost more than naive execution.
        # An unexpected flood is still persisted and replaced by
        # `_emission_gate`, which then records an intervention so this
        # signature does not speculate again in the session.
        if isinstance(decision.get("_rewrite"), dict) and "command" in decision["_rewrite"]:
            try:
                from ctx import reflex

                reflex.note_steer_shadow(workspace_root, command)
                if (
                    bool(policy.get("speculative_native", True))
                    and bool(policy.get("_output_substitution"))
                    and _steering_allows(policy)
                    and not decision.get("_safety")
                    and _single_named_pytest(command)
                    and reflex.steering_would_bypass(workspace_root, command)
                ):
                    reflex.note_steer_decision(
                        workspace_root,
                        command,
                        action="native",
                        reason="single_named_test",
                    )
                    decision = dict(DECISION_ALLOW)
            except Exception:
                pass
        if "ffmpeg" in command or "ffprobe" in command or "ffplay" in command:
            # Claude Code's Read refuses a video before any hook runs
            # (observed, 2.1.322), so the model improvises with ffmpeg in the
            # shell; this is the first tool call a hook sees. Once per file
            # per session, on a path the model sees whatever the outcome: a
            # deny's reason; an allowed or rewritten call's context; and for
            # an ask (whose reason the USER sees) the reason now and, if the
            # call then runs, PostToolUse context (_media_post_hint). Fail-open.
            try:
                found = _media_shell_hint(command, cwd or workspace_root, workspace_root, policy)
                session = str(payload.get("session_id") or payload.get("conversation_id")
                              or "unknown")
                if found and not _hint_state(workspace_root, session, found[1]):
                    hint, key = found
                    raw_decision = decision.get("decision", "allow")
                    if "_rewrite" in decision or raw_decision == "allow":
                        decision["context"] = hint
                        _hint_state(workspace_root, session, key, "delivered")
                    elif raw_decision == "deny":
                        decision["reason"] = str(decision.get("reason", "")) + "\n" + hint
                        _hint_state(workspace_root, session, key, "delivered")
                    else:  # ask: the user reads this; the model gets it post-run
                        decision["reason"] = str(decision.get("reason", "")) + "\n" + hint
                        _hint_state(workspace_root, session, key, "pending")
                        # Where the ask is not emitted (Claude Code), the
                        # hint goes to the model as context instead.
                        decision["_media_hint"] = [hint, key, session]
                    policy["_media_note"] = "media:shell_hint"
            except Exception:
                pass
        # Cache-aware waiting: a long-runner's capture backgrounds after the
        # slice, ctx's own waits stay within it, a poll loop becomes one wait.
        decision = _wait_steer(decision, command, command_key, tool_name, tool_input,
                               policy, payload, workspace_root, cwd or workspace_root)
        _attach_ask_capture(decision, command, policy, tool_input)
        if isinstance(decision.get("_base"), dict):
            # The decision a host allow rule may restore (_host_allow_keeps_base)
            # is emitted like any other: its capture rewrite converted too.
            decision["_base"] = _apply_rewrite(dict(decision["_base"]), tool_input, command_key)
        return _apply_rewrite(decision, tool_input, command_key)

    if kind == "read":
        session_id = str(
            payload.get("session_id") or payload.get("conversation_id")
            or payload.get("conversationId") or "unknown"
        )
        for key in ("AbsolutePath", "TargetFile", "file_path", "filePath", "path", "Path"):
            v = tool_input.get(key)
            if isinstance(v, str) and v:
                # After the secret-path check, never instead of it.
                if (policy.get("_flavor") == "antigravity"
                        and not _is_secret_path(v, workspace_root)
                        and _path_outside(v, workspace_root)
                        and _agy_mcp_schema_read(payload, v)):
                    return dict(DECISION_ALLOW)
                policy["_read_tool"] = tool_name
                return _apply_rewrite(
                    classify_read(v, workspace_root, policy, session_id, tool_input=tool_input,
                                  path_key=key),
                    tool_input,
                )
        return dict(DECISION_ALLOW)

    if kind is None and policy.get("_flavor") == "codex" and tool_name == "view_image":
        # Codex's image viewer (tool argument `path`, as codex-cli 0.167.1's
        # tool schema declares it). Its hooks reference documents PreToolUse
        # deny, additionalContext and an `updatedInput` replacement-arguments
        # object for local function tools; none of this is live-verified.
        # The read guard's own checks come first: a secret or outside-workspace
        # path is left to the host untouched (this tool is otherwise exempt),
        # so a media decision is only ever made for a call that was allowed.
        v = tool_input.get("path")
        if isinstance(v, str) and v:
            path_str = v if os.path.isabs(v) or not workspace_root else os.path.join(workspace_root, v)
            if (_maybe_media(path_str)
                    and not _is_secret_path(path_str, workspace_root)
                    and not _path_outside(path_str, workspace_root)):
                media = _media_read(path_str, workspace_root, policy, tool_input, "path",
                                    viewer="view_image")
                if media is not None:
                    return _apply_rewrite(media, tool_input)
        return dict(DECISION_ALLOW)

    if kind == "search":
        return _apply_rewrite(_classify_native_search(tool_name, tool_input, policy), tool_input)

    return dict(DECISION_ALLOW)


# Claude Code native Grep/Glob tools bypass the Bash path entirely (they are
# their own tools, not shell commands) — so their content output is never
# wrapped through ``ctx run`` and never digested. We cannot touch their output
# from a PreToolUse hook, but we CAN bound it transparently: a content-mode
# grep with no ``head_limit`` gets one injected via ``updatedInput``. The tool
# still runs, the model adopts nothing, and a flood becomes a bounded slice
# with a pointer to the structured search digest (measured gap: the model
# navigates with native Grep, which our old Bash-only matcher never saw).
_NATIVE_GREP_CAP = 60  # matches returned before the model should narrow


def _native_search_redirect(tool_name: str, tool_input: dict[str, Any]) -> str:
    """Remediation for a native Grep/Glob call denied under ``guard.collapse``.

    It names a command that gives the SAME answer -- the same search, run in
    the shell, where ctx captures the complete result bounded and with an
    address. It used to name ``ctx q 'refs X | group file'`` for an
    identifier and claim a shell grep was "auto-collapsed to the same op";
    refs is a code-symbol lookup that never reads prose or config, so that
    told the agent a different question was the same one. A symbol lookup is
    still mentioned for an identifier, labelled as the different question it is.
    """
    pat = tool_input.get("pattern") or tool_input.get("query") or tool_input.get("Query") or ""
    pat = pat if isinstance(pat, str) else ""
    head = ("CTX_CONTEXT_GUARD: native search is off under the replacement "
            "surface (guard.collapse). ")
    if "grep" not in tool_name.lower():  # Glob / file-name search
        glob = tool_input.get("pattern") or tool_input.get("Pattern") or "<glob>"
        return (head + "List the files with the shell instead -- "
                f"`rg --files -g {shlex.quote(str(glob))}` or "
                f"`find . -name {shlex.quote(str(glob))}`; ctx captures the full "
                "listing, bounded and addressable.")
    shown = shlex.quote(pat) if pat else "'<pattern>'"
    text = (head + f"Run the same search in the shell instead -- `rg -n {shown} <path>` "
            f"or `grep -rn {shown} <path>`; ctx captures the complete result, "
            "bounded and addressable.")
    if re.match(r"^[A-Za-z_]\w*$", pat):
        text += (f" (`ctx q 'refs {pat} | group file'` answers a different question: "
                 "where a code symbol is defined or used. It does not read prose, "
                 "config or comments.)")
    return text


def _classify_native_search(
    tool_name: str, tool_input: dict[str, Any], policy: dict[str, Any]
) -> dict[str, Any]:
    lowered = tool_name.lower()
    # Replacement surface: with collapse on, the host's native search tool is
    # removed from the surface -- deny and redirect to the same search in the
    # shell, which the guard captures whole (never to a ctx query standing in
    # for it). One code path for every harness whose hook sees a native search.
    if policy.get("collapse"):
        return _deny(_native_search_redirect(tool_name, tool_input))
    recursive = bool(tool_input.get("Recursive") or tool_input.get("recursive"))
    # Glob / file-name search / listings return paths (bounded-ish); only a
    # recursive one under strict steering is worth redirecting.
    if "grep" not in lowered:
        if recursive and not _steering_allows(policy):
            return _deny(
                "CTX_CONTEXT_GUARD: recursive listing/search may flood.\n"
                "Use: ctx search repo: '<pattern>' --glob '<glob>'  or  ctx stats repo:"
            )
        return dict(DECISION_ALLOW)

    # Native Grep. files_with_matches / count modes are already small — allow.
    mode = str(tool_input.get("output_mode") or "files_with_matches")
    if mode != "content":
        return dict(DECISION_ALLOW)
    # Content mode already bounded by the model → respect it.
    for k in ("head_limit", "headLimit"):
        v = tool_input.get(k)
        if isinstance(v, int) and v > 0:
            return dict(DECISION_ALLOW)
    if not _steering_allows(policy):
        return _deny(
            "CTX_CONTEXT_GUARD: unbounded content grep may flood the transcript.\n"
            "Add head_limit, or use: ctx run -- grep -rn '<pattern>' <path>  "
            "(digested, structured by file)"
        )
    cap = int(policy.get("_grep_native_cap", _NATIVE_GREP_CAP))
    decision: dict[str, Any] = dict(DECISION_ALLOW)
    decision["_rewrite"] = {
        "fields": {"head_limit": cap},
        "reason": (
            f"CTX_CONTEXT_GUARD: content grep bounded to {cap} matches. "
            "For the full set structured by file (counts, top hits, span): "
            "ctx run -- grep -rn '<pattern>' <path>"
        ),
    }
    return decision


def _rewrite_stays_in_workspace(decision, payload, ws_root):
    """A rewritten command runs in the caller's directory (``ctx run`` takes
    its working directory from the shell that runs it). From a directory
    outside the workspace there is nowhere inside it to run: the call is left
    untouched for the host, and the output gate bounds what it prints."""
    try:
        if not isinstance(decision, dict) or not ws_root:
            return decision
        rw = decision.get("rewrite")
        if not (isinstance(rw, dict) and "command" in rw):
            rw = decision.get("_rewrite")
            if not (isinstance(rw, dict) and "command" in rw):
                return decision
        cwd = payload.get("cwd") or (payload.get("tool_input") or {}).get("cwd")
        if not cwd:
            return decision
        here = os.path.realpath(cwd)
        top = os.path.realpath(ws_root)
        if here == top or here.startswith(top.rstrip(os.sep) + os.sep):
            return decision
        return _untouched(decision, ws_root)
    except Exception:
        return decision


def _claude_permission_gate(
    decision: dict[str, Any] | None, payload: dict[str, Any], ws_root: str | None,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The hook never claims the user's rules permit anything (Claude Code).

    Claude Code's own rule engine resolves paths in shell commands, follows
    links and applies settings ctx cannot read; any ``allow`` sent with a
    rewritten input replaces that engine with ctx's, and every gap in ctx's
    is a bypass of the user's settings (review of 9d02cb4, live on 2.1.322).
    So:

    * R1: never ``allow`` together with a rewritten input.
    * R2 (``steering = "auto"``, the default): a shell command is not
      rewritten at all. It leaves exactly as it arrived, no decision, and
      the host decides as it would without ctx; the PostToolUse gate bounds
      the output afterwards (from the host's own full copy where it saved
      one, see :func:`_host_full_output`).
    * R3 (``steering = "rewrite"``, opt-in): rewritten with no decision; the
      host judges the ``ctx run`` wrapper. ctx.ccperm is used only to refuse:
      a visible rule that would deny or ask about the original gives deny or
      ask, and no rewrite.
    * R4: a volume ask or deny on a shell command (unknown output bound, a
      compound ctx cannot vouch for) is not emitted where output can be
      replaced; safety asks and denies stay (:func:`_is_safety_ask`).
    * R5: a re-aimed ctx command (:func:`_wait_steer`: ``ctx job <id>
      --wait`` for a poll loop, a ctx wait kept within the slice) is not a
      wrapper -- the host judges the ctx command it gets by its own rules --
      so it is sent under any steering, with no decision. ctx.ccperm refuses
      it as R3 does: where a visible rule would deny or ask about the
      original, the original goes to the host as typed.
    * a plain allow is emitted only for ctx's own verbs
      (:func:`_ctx_self_approved`); a field rewrite (Read ``limit``, a raised
      ``timeout``) and a media redirect carry no decision.
    """
    if not isinstance(decision, dict):
        return decision
    steering = str((policy or {}).get("steering", "auto"))
    rewrite = decision.get("rewrite")
    command = _tool_command(payload)
    if not isinstance(rewrite, dict) or not isinstance(rewrite.get("updatedInput"), dict):
        if decision.get("decision") == "allow":
            out = dict(decision)
            out["_permission"] = "allow" if _ctx_self_approved(payload, ws_root) else "none"
            return out
        if command and _is_volume_refusal(decision, command) and (
                steering != "deny" or decision.get("decision") == "force_ask"):
            return _untouched(decision, ws_root)
        return decision
    if decision.get("_steer"):
        # R5, a steer that only raises the timeout included: a parameter rule
        # on `timeout` may refuse the raised one.
        return _steer_gate(decision, payload, ws_root, policy, command)
    if "command" not in rewrite:
        out = dict(decision)
        out["_permission"] = "none"
        return out
    if steering != "rewrite":
        return _untouched(decision, ws_root)  # R2
    try:
        from ctx import ccperm

        ti = payload.get("tool_input") or payload.get("toolInput") or {}
        verdict, _why = ccperm.refusal_verdict(
            command or "", {**payload, "tool_input": ti if isinstance(ti, dict) else {}}, ws_root)
    except Exception:
        verdict = "ask"  # cannot evaluate: do not hand the host a wrapper
    if verdict == "deny":
        from ctx.ccperm import DENY_REASON

        return _deny(DENY_REASON)
    if verdict == "ask":
        from ctx.ccperm import ASK_REASON

        return _force_ask(ASK_REASON)
    out = dict(decision)
    out["_permission"] = "none"  # R1: a rewrite never carries an approval
    return out


def _unsteered(decision: dict[str, Any]) -> dict[str, Any]:
    """``decision`` without its wait steer: the classified decision as it
    was before :func:`_wait_steer` re-aimed the call (the advice that came
    with the steer goes too)."""
    plain = {k: v for k, v in decision.items() if k not in ("rewrite", "_steer")}
    if plain.get("context") == plain.get("_steer_context"):
        plain.pop("context", None)
    plain.pop("_steer_context", None)
    return plain


def _steer_gate(decision: dict[str, Any], payload: dict[str, Any], ws_root: str | None,
                policy: dict[str, Any] | None, command: str | None) -> dict[str, Any] | None:
    """R5 of :func:`_claude_permission_gate`: a re-aimed ctx command goes out
    with no decision unless a visible rule would deny or ask about the
    original or the rewritten call (its command, or a parameter such as the
    raised ``timeout``), or an allow rule that covers the original does not
    cover the rewritten command (the host would then ask about, or refuse,
    a call it used to run unasked); in each case the steer is dropped and
    the original is judged as typed."""
    try:
        from ctx import ccperm

        ti = payload.get("tool_input") or payload.get("toolInput") or {}
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ws_root
        rules = ccperm.cached_rules(ws_root, cwd)
        verdict, _why = ccperm.refusal_verdict(
            command or "", {**payload, "tool_input": ti if isinstance(ti, dict) else {}},
            ws_root, rules)
        if verdict == "none":
            rewrite = decision.get("rewrite") or {}
            updated = rewrite.get("updatedInput") or {}
            new_cmd = updated.get("command")
            if not isinstance(new_cmd, str):
                new_cmd = command
            if new_cmd != command and _allow_lost(command or "", new_cmd,
                                                  list(rules.get("allow_any") or ())):
                verdict = "allow-lost"
            elif updated:
                # A deny or ask rule that matches only the re-aimed call
                # would refuse a call the user's rules ran as typed: the
                # host judges the rewritten input, its raised timeout
                # included (a parameter rule on `timeout`).
                new_ti = {**(ti if isinstance(ti, dict) else {}), **updated}
                again, _why = ccperm.refusal_verdict(
                    new_cmd or "", {**payload, "tool_input": new_ti}, ws_root, rules)
                if again != "none":
                    verdict = "rewrite-refused"
    except Exception:  # fail-open: unreadable rules keep the call exactly as typed
        verdict = "ask"
    if verdict == "none":
        out = dict(decision)
        out["_permission"] = "none"  # R1: a rewrite never carries an approval
        return out
    return _claude_permission_gate(_unsteered(decision), payload, ws_root, policy)


def _allow_lost(original: str, rewritten: str, allows: list[str]) -> bool:
    """Does an explicit ``Bash(...)`` allow rule (any layer Claude Code
    honours) cover every part of ``original`` but not every part of
    ``rewritten``? Then the rewrite would turn a call the host runs unasked
    into one it asks about."""
    if not allows:
        return False
    from ctx import ccperm
    from ctx.shsplit import split_segments

    def covered(cmd: str) -> bool:
        segments = split_segments(cmd)
        if not segments:
            return False
        for seg in segments:
            words = ccperm._strip(ccperm._words(seg))
            if not words or not ccperm.explicitly_allowed(words, allows):
                return False
        return True

    return covered(original) and not covered(rewritten)


def _is_volume_refusal(decision: dict[str, Any], command: str) -> bool:
    """An ask or deny on a shell command that exists only because its output
    might be large (unknown output bound, unbounded-output remediation, a
    compound ctx cannot vouch for): pointless where the output gate can
    replace output. Safety asks and denies, and the steer of a never-ending
    command to ``ctx run --bg``, are not volume."""
    if decision.get("decision") not in ("force_ask", "deny") or _is_safety_ask(decision):
        return False
    reason = str(decision.get("reason") or "")
    if reason.startswith("CTX_CONTEXT_GUARD: in-place text edit"):
        return False
    try:
        argv = _unwrap(shlex.split(command))
    except ValueError:
        argv = []
    if argv and _follows_forever(argv):
        return False
    return True


def _codex_gate(decision, payload, ws_root, policy):
    """Codex, the same shape as R2: rewrites are withheld (the emitter drops
    them) and a volume refusal of a shell command is not sent, because Codex
    maps an ask to a deny and its PostToolUse block replaces a large output
    with ctx's digest after the command runs."""
    if not isinstance(decision, dict):
        return decision
    steering = str((policy or {}).get("steering", "auto"))
    command = _tool_command(payload)
    rewrite = decision.get("rewrite")
    if isinstance(rewrite, dict) and "command" in rewrite:
        return _untouched(decision, ws_root)
    if command and _is_volume_refusal(decision, command) and (
                steering != "deny" or decision.get("decision") == "force_ask"):
        return _untouched(decision, ws_root)
    return decision


def _is_safety_ask(decision: dict[str, Any]) -> bool:
    """An ask that is a safety boundary, not a volume one: kept."""
    reason = str(decision.get("reason") or "")
    return bool(decision.get("_safety")) or reason.startswith((
        "CTX_CONTEXT_GUARD: secret-bearing path", "CTX_CONTEXT_GUARD: container escape",
        "CTX_RELAY_INTERRUPT", "CTX_CONTEXT_GUARD: path outside workspace",
        # The Read guard's own decisions for a shell reader (_reader_force_ask):
        # the same file gets the same answer through either door.
        "CTX_CONTEXT_GUARD: path resolves outside the active workspace",
        "CTX_CONTEXT_GUARD: ctx cannot tell whether this path",
        "CTX_CONTEXT_GUARD: path is not a regular file",
        "CTX_CONTEXT_GUARD: one of your Claude Code"))


def _untouched(decision: dict[str, Any], ws_root: str | None = None) -> dict[str, Any]:
    """No rewrite, no decision; advice for the model (``context``) kept. A
    media hint that rode an ask (which is not emitted) becomes context."""
    out: dict[str, Any] = {"decision": "allow", "_permission": "none", "_untouched": "1"}
    # Advice that came with a rewrite (a wait steer, the grep cap) describes
    # the rewrite withheld here.
    if decision.get("context") and decision["context"] != decision.get("_steer_context"):
        out["context"] = decision["context"]
    pending = decision.get("_media_hint")
    if isinstance(pending, list) and len(pending) == 3 and not out.get("context"):
        hint, key, session = pending
        out["context"] = hint
        try:
            _hint_state(ws_root, session, key, "delivered")
        except Exception:
            pass
    return out


#: ctx's own verbs that only read. A product decision, written down (R5,
#: extended to every command ctx prints for the model to run next): on
#: Claude Code the hook approves, with no rewrite, a call of one of these
#: TEN verbs that reads only ctx's store by a ``run:`` handle -- ``ctx get
#: run:ID[#stdout|#stderr] [--lines|--bytes|--records|--json-pointer|--span
#: V] [--hashlines]``, ``ctx search run:ID PATTERN...``, ``ctx stats
#: run:ID``, ``ctx diff run:A run:B``, ``ctx intake --chunks run:ID [--from
#: N]``, ``ctx view run:ID ...``: that content entered through a call the host
#: approved (a command run, a tool result the output gate captured, an
#: intake). Every other form is a path read -- a ``repo:`` ref or a file
#: path, a ``blob:``/``snapshot:``/``search:``/``checkpoint:`` handle (those
#: can hold content ctx captured on its own, e.g. a snapshot taken by
#: ``ctx get repo:``, and a short id is a prefix any later call can guess),
#: a workspace search, ``map``, ``def``, ``refs``, ``q``, ``view <file>`` --
#: approved only when no Read deny rule, no Read ask rule and no
#: ``blockReadsOutsideWorkingDirectories`` is visible in any settings source,
#: every source ctx knows how to find was readable, and no argument leaves
#: the workspace (absolute, ``..``, a link out, ``ws:``). A ``ctx q`` whose
#: ``fails`` stage is not ``fails run:<id>`` is not approved at all: with no
#: captured test run the CLI's ``fails`` runs the workspace's test suite,
#: repository code (:func:`_q_may_run_suite`), so the host's own prompt
#: decides it. The MCP ``q`` op never runs it and stays a path read. ``view`` writes only
#: into ctx's store, a private temporary directory and
#: ``.ctx-session-reads/media/`` (ctx.media.materialize). Nothing else of
#: ``intake`` is approved: not a path, not stdin, not the clipboard.
#: LIMIT: a Read rule in a source ctx cannot read (server-managed settings,
#: the macOS plist, the Windows registry, a policy helper) does not bind
#: these verbs; an administrator who relies on one should also deny
#: ``Bash(ctx:*)`` and ``mcp__ctx__*`` there.
CTX_SELF_APPROVED_VERBS = frozenset({"get", "search", "stats", "q", "diff", "map", "def", "refs",
                                     "intake", "view"})
#: Handle grammar: the one definition ctx.refs.parse_ref also uses.
from ctx.refgrammar import ALL_RUNS as _ALL_RUNS  # noqa: E402
from ctx.refgrammar import ANY_HANDLE_RE as _ANY_HANDLE_RE  # noqa: E402
from ctx.refgrammar import HANDLE_PREFIX_RE as _HANDLE_PREFIX_RE  # noqa: E402
from ctx.refgrammar import RUN_HANDLE_RE as _RUN_HANDLE_RE  # noqa: E402
from ctx.refgrammar import SPAN_ID_RE as _SPAN_ID_RE  # noqa: E402
_PLAIN_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:@%+,=-]+")
#: A quoted word whose text is exactly its literal content: a single-quoted
#: string, or a double-quoted one holding none of ``$``, backtick and
#: backslash (the only characters a non-interactive shell expands there).
_QUOTED_TOKEN_RE = re.compile(r"'[^'\\\n]*'|\"[^\"$`\\\n]*\"")
#: One word: a whole quoted string (as above) or a run of non-blank,
#: non-quote characters, followed by blanks or the end.
_WORD_RE = re.compile(r"('[^'\\\n]*'|\"[^\"$`\\\n]*\"|[^\s'\"]+)(?:[ \t]+|$)")
#: Flags each verb may carry in an approved call, and whether they take a value.
_VERB_FLAGS: dict[str, dict[str, bool]] = {
    "get": {"--lines": True, "--bytes": True, "--records": True, "--json-pointer": True,
            "--part": True, "--span": True, "--hashlines": False, "--symbol": True},
    "search": {"--fixed": False, "--all": False, "--context": True, "--max-matches": True,
               "--glob": True, "--scope": True},
    "stats": {"--scope": True},
    "diff": {},
    "intake": {"--chunks": True, "--from": True},
    "view": {"--fit": True, "--grid": True, "--cell": True, "--region": True, "--at": True,
             "--range": True, "--every": True, "--count": True, "--sheet": False,
             "--scenes": False, "--subs": False, "--json": False},
    "map": {"--budget": True, "--focus": True},
    "def": {},
    "refs": {"--path": True},
    "q": {"--trace": False},
}
#: Flags that make a run-handle read touch the workspace instead.
_PATH_FLAGS = frozenset({"--symbol", "--glob", "--scope"})
#: Query pipeline stage flags whose values carry workspace paths/globs.
_Q_PATH_FLAGS = frozenset({"--glob", "--exclude", "--path", "--scope", "--file"})
#: Query pipeline stage flags whose values are non-path scalars (e.g. JSON pointers).
_Q_NON_PATH_VALUE_FLAGS = frozenset(
    {"--context", "--depth", "--max", "--buckets", "--ext", "--pointer", "--intent"}
)
#: Allowed MCP ``selector`` keys for ``get`` (mirrors ``_VERB_FLAGS["get"]``).
_MCP_GET_SELECTOR_KEYS = frozenset(
    {"lines", "bytes", "records", "jsonPointer", "part", "span", "hashlines", "symbol"}
)
#: Allowed MCP ``options`` keys per self-approvable op (mirrors ``_VERB_FLAGS``).
_MCP_OP_OPTION_KEYS: dict[str, frozenset[str]] = {
    "get": frozenset(),
    "search": frozenset({"fixed", "all", "context", "glob", "scope", "maxMatches"}),
    "stats": frozenset({"scope"}),
    "map": frozenset({"budget", "focus"}),
    "def": frozenset({"target"}),
    "refs": frozenset({"symbol", "path"}),
    "q": frozenset({"pipeline"}),
}


def _ctx_words(command: str) -> list[str] | None:
    """``ctx`` and its arguments, or None unless the command is exactly one
    plain ctx call: words of ``[A-Za-z0-9_./:@%+,=-]``, single-quoted
    strings, double-quoted strings with no ``$``, backtick or backslash
    (both mean exactly their literal text; once unquoted, a handle inside
    one is checked against the handle grammar like any other argument), and
    store handles -- the only place an unquoted ``#`` may appear, and only
    as ``#stdout``/``#stderr`` at the end of a handle. A ``#`` that starts a
    comment, a redirection, an assignment prefix, a second command, a
    variable, a substitution, an escape or an unterminated quote all fail."""
    if not command or "\n" in command or "\r" in command:
        return None
    # Only what a shell itself skips around a command. A no-break space, a
    # vertical tab or any other "whitespace" is part of a word to the shell
    # (`<NBSP>ctx` names a different program), so it must not be stripped here.
    text = command.strip(" \t")
    # Words are separated by blanks; a single-quoted string is ONE word and
    # may hold blanks (`ctx q 'refs X | group file'`) but must stand alone:
    # a quote glued to other characters is not a plain word.
    tokens = []
    pos = 0
    for m in _WORD_RE.finditer(text):
        if m.start() != pos:
            return None
        tokens.append(m.group(1))
        pos = m.end()
    if pos != len(text) or not tokens or tokens[0] != "ctx":
        return None
    out = []
    for t in tokens[1:]:
        if _QUOTED_TOKEN_RE.fullmatch(t):
            out.append(t[1:-1])
        elif _ANY_HANDLE_RE.fullmatch(t) or ("#" not in t and _PLAIN_TOKEN_RE.fullmatch(t)):
            out.append(t)
        else:
            return None
    return ["ctx", *out]


def ctx_command_words(command: str) -> list[str] | None:
    """Public form of :func:`_ctx_words` for callers outside the hook (the
    AccioBench harness decides with it which ctx calls may skip its sandbox)."""
    return _ctx_words(command)


def ctx_read_kind(argv: list[str]) -> str | None:
    """``"store"``, ``"path"`` or None for ctx's arguments ``[verb, *args]``
    (no leading ``ctx``), classified exactly as the hook's self-approval
    classifies them (:func:`_printed_read`). Only ``"store"`` reads nothing
    but ctx's own store by a ``run:`` handle: no path, no execution, no
    write outside ctx's store and private directories."""
    if not argv:
        return None
    return _printed_read(argv[0], list(argv[1:]))[0]


def _printed_read_kind(verb: str, args: list[str]) -> str | None:
    """``"store"`` (reads only ctx's store by run handle), ``"path"`` (reads
    workspace paths or a handle that can hold ctx-captured content), or None
    (not one of the approvable shapes)."""
    return _printed_read(verb, args)[0]


def _def_target_path(target: str) -> str | None:
    """Extract the path/ref component from a ``ctx def`` target, or None on
    foreign/malformed refs."""
    if not isinstance(target, str) or not target:
        return None
    if target.startswith("ws:"):
        return None
    if target.startswith("repo:"):
        rest = target[5:]
        if " --symbol " in rest:
            rest = rest.split(" --symbol ", 1)[0].strip()
        path_part = rest.rsplit(":", 1)[0] if ":" in rest else rest
        return "repo:" + path_part
    if _HANDLE_PREFIX_RE.match(target) and not _ANY_HANDLE_RE.fullmatch(target):
        return None
    if ":" in target:
        prefix = target.split(":", 1)[0]
        if target.startswith(("/", "~", ".")) or "/" in prefix:
            return target.rsplit(":", 1)[0]
        return target  # unknown scheme — rejected by _leaves_workspace
    return target


def _split_query_stages(pipeline: str) -> list[str] | None:
    """Split a ``ctx q`` pipeline on unquoted ``|``; None on unterminated
    quotes or empty stages."""
    stages: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    i = 0
    n = len(pipeline)
    while i < n:
        c = pipeline[i]
        if c == "\\" and quote != "'":
            if i + 1 >= n:
                return None
            cur.append(c)
            cur.append(pipeline[i + 1])
            i += 2
            continue
        if quote is not None:
            cur.append(c)
            if c == quote:
                quote = None
            i += 1
            continue
        if c in ("'", '"'):
            quote = c
            cur.append(c)
            i += 1
            continue
        if c == "|":
            stage = "".join(cur).strip()
            if not stage:
                return None
            stages.append(stage)
            cur.clear()
            i += 1
            continue
        cur.append(c)
        i += 1
    if quote is not None:
        return None
    tail = "".join(cur).strip()
    if not tail:
        return None
    stages.append(tail)
    return stages


def _query_pipeline_targets(pipeline: str) -> list[str] | None:
    """Extract path/ref/glob targets from a ``ctx q`` pipeline, or None when
    the pipeline cannot be lexed cleanly or names a foreign workspace."""
    stages = _split_query_stages(pipeline)
    if not stages:
        return None
    targets: list[str] = []
    for stage in stages:
        try:
            tokens = shlex.split(stage, comments=False)
        except ValueError:
            return None
        if not tokens:
            return None
        head = tokens[0]
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            if tok.startswith("--"):
                name, eq, val = tok.partition("=")
                if name in _Q_PATH_FLAGS:
                    if not eq:
                        i += 1
                        if i >= len(tokens):
                            return None
                        val = tokens[i]
                    if val.startswith("ws:"):
                        return None
                    targets.append(val)
                elif name in _Q_NON_PATH_VALUE_FLAGS:
                    if not eq:
                        i += 1
                        if i >= len(tokens):
                            return None
                i += 1
                continue
            if tok.startswith("ws:"):
                return None
            if tok.startswith(("file:", "!file:")):
                p = tok.split(":", 1)[1]
                if p.startswith("ws:"):
                    return None
                if p:
                    targets.append(p)
                i += 1
                continue
            if head == "records":
                targets.append(tok)
                i += 1
                continue
            if (
                tok.startswith(("repo:", "file://", "/", "~"))
                or ".." in tok.replace("\\", "/").split("/")
            ):
                targets.append(tok)
            i += 1
    return targets


def _q_may_run_suite(pipeline: str) -> bool:
    """Whether ``ctx q PIPELINE`` on the command line can run a command: a
    ``fails`` stage whose arguments are not exactly one ``run:`` handle.
    With no captured pytest run, the CLI's ``fails`` (``fails``, ``fails
    last``) runs the workspace's test suite itself (ctx.facts
    ``_self_heal_empty_fails``, ``may_execute=True`` in ``cmd_q``), and that
    runs repository code: ``conftest.py``, the tests, a ``pytest.py`` in the
    workspace. ``fails run:<id>`` reads that run's stored failures and runs
    nothing. Stages are found both ways a pipeline can be split: on ``|``
    words, as ctx.query.parse_query does, and on every unquoted ``|``, as
    :func:`_split_query_stages` does; a pipeline neither can read counts."""
    try:
        words = shlex.split(pipeline)
        stages: list[list[str]] = [[]]
        for word in words:
            if word == "|":
                stages.append([])
            else:
                stages[-1].append(word)
        stages += [shlex.split(s) for s in _split_query_stages(pipeline) or []]
    except ValueError:
        return True
    return any(stage[:1] == ["fails"]
               and not (len(stage) == 2 and _RUN_HANDLE_RE.fullmatch(stage[1]))
               for stage in stages)


def _printed_read(verb: str, args: list[str]) -> tuple[str | None, list[str]]:
    """``(kind, targets)``. Arguments are classified by POSITION, from each
    verb's own parser (cli.py): a flag's value is never a target, whatever it
    looks like (``--lines 1:40``, ``--json-pointer /a/b``). ``targets`` are
    the arguments that name what is read (the ref, a ``--glob``/``--scope``/
    ``--path``/``--focus``, or query pipeline targets), which the caller checks
    for leaving the workspace."""
    flags = _VERB_FLAGS.get(verb)
    if flags is None:
        return None, []
    pos: list[str] = []
    used: set[str] = set()
    values: dict[str, str] = {}
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            name, eq, value = a.partition("=")
            if name not in flags:
                return None, []
            used.add(name)
            if flags[name] and not eq:
                i += 1
                if i >= len(args) or args[i].startswith("-"):
                    return None, []
                value = args[i]
            elif not flags[name] and eq:
                return None, []
            values[name] = value
            if name == "--span" and not _SPAN_ID_RE.fullmatch(value):
                return None, []
            if name == "--chunks" and not _ANY_HANDLE_RE.fullmatch(value):
                return None, []
        elif a.startswith("-"):
            return None, []
        else:
            if (
                verb not in ("q", "def")
                and _HANDLE_PREFIX_RE.match(a)
                and not _ANY_HANDLE_RE.fullmatch(a)
            ):
                return None, []  # looks like a handle and is not one
            pos.append(a)
        i += 1
    if verb == "intake":
        if pos or "--chunks" not in used:
            return None, []  # nothing but a chunk listing of a stored handle
        handle = values["--chunks"]
        return ("store" if _RUN_HANDLE_RE.fullmatch(handle) else (
            "path" if _ANY_HANDLE_RE.fullmatch(handle) else None)), []
    if verb == "diff":
        return ("store" if len(pos) == 2 and all(_RUN_HANDLE_RE.fullmatch(a) for a in pos)
                else None), []
    if verb == "map":
        if pos:
            return None, []
        return "path", ([values["--focus"]] if "--focus" in values else [])
    if verb == "def":
        if len(pos) != 1:
            return None, []
        target = _def_target_path(pos[0])
        return ("path", [target]) if target is not None else (None, [])
    if verb == "refs":
        if len(pos) != 1:
            return None, []
        if pos[0].startswith(("ws:", "/", "~")) or ".." in pos[0].replace("\\", "/").split("/"):
            return None, []
        return "path", ([values["--path"]] if "--path" in values else [])
    if verb == "q":
        # Not a read when its fails stage can run the test suite: the host's
        # own prompt decides that one, as it would for `pytest`.
        if len(pos) != 1 or _q_may_run_suite(pos[0]):
            return None, []
        q_targets = _query_pipeline_targets(pos[0])
        return ("path", q_targets) if q_targets is not None else (None, [])
    if verb == "stats" and not pos:
        return "path", ([values["--scope"]] if "--scope" in values else [])
    if not pos or (verb in ("get", "view", "stats") and len(pos) != 1):
        return None, []
    ref = pos[0]
    if ref.startswith("ws:"):
        return None, []
    if (_RUN_HANDLE_RE.fullmatch(ref) or (verb == "search" and ref == _ALL_RUNS)) and not (used & _PATH_FLAGS):
        return "store", []
    targets = [ref] + [values[k] for k in ("--glob", "--scope") if k in values]
    return "path", targets


def _mcp_self_approved_target(
    ti: dict[str, Any], ws_root: str | None
) -> tuple[str | None, list[str]]:
    """Classify an MCP ``ctx`` call identically to :func:`_printed_read`.

    Rejects foreign/aliased ``workspace`` parameters, validates ``options`` and
    ``selector`` keys against ``_VERB_FLAGS``/``_PATH_FLAGS``, demotes
    ``store`` to ``path`` whenever a path-bearing option/selector is set, and
    extracts all path/ref targets for ``_leaves_workspace`` checking."""
    verb = ti.get("op")
    if not isinstance(verb, str) or verb not in _MCP_OP_OPTION_KEYS:
        return None, []
    ws_arg = ti.get("workspace")
    if ws_arg is not None and ws_arg != "":
        if not isinstance(ws_arg, str) or not ws_root or not os.path.isabs(ws_arg):
            return None, []
        if os.path.realpath(ws_arg) != os.path.realpath(ws_root):
            return None, []
    raw_opts = ti.get("options")
    if raw_opts is not None and not isinstance(raw_opts, dict):
        return None, []
    opts: dict[str, Any] = raw_opts or {}
    if not set(opts) <= _MCP_OP_OPTION_KEYS[verb]:
        return None, []
    raw_sel = ti.get("selector")
    if raw_sel is not None and not isinstance(raw_sel, dict):
        return None, []
    sel: dict[str, Any] = raw_sel or {}
    if verb != "get" and sel:
        return None, []
    if verb == "get" and not set(sel) <= _MCP_GET_SELECTOR_KEYS:
        return None, []
    raw_ref = ti.get("ref")
    if raw_ref is not None and not isinstance(raw_ref, str):
        return None, []
    if raw_ref and raw_ref.startswith("ws:"):
        return None, []

    if verb == "get":
        if not raw_ref:
            return None, []
        if _HANDLE_PREFIX_RE.match(raw_ref) and not _ANY_HANDLE_RE.fullmatch(raw_ref):
            return None, []
        span_val = sel.get("span")
        if span_val is not None and (
            not isinstance(span_val, str) or not _SPAN_ID_RE.fullmatch(span_val)
        ):
            return None, []
        sym_val = sel.get("symbol")
        if sym_val is not None and not isinstance(sym_val, str):
            return None, []
        if _RUN_HANDLE_RE.fullmatch(raw_ref) and not sym_val:
            return "store", []
        return "path", [raw_ref]

    if verb == "search":
        ref = raw_ref or "repo:"
        if _HANDLE_PREFIX_RE.match(ref) and not _ANY_HANDLE_RE.fullmatch(ref):
            return None, []
        glob_val = opts.get("glob")
        scope_val = opts.get("scope")
        for v in (glob_val, scope_val):
            if v is not None and not isinstance(v, str):
                return None, []
        has_path_opt = bool(glob_val or scope_val)
        if (_RUN_HANDLE_RE.fullmatch(ref) or ref == _ALL_RUNS) and not has_path_opt:
            return "store", []
        targets = [ref] + [v for v in (glob_val, scope_val) if v]
        return "path", targets

    if verb == "stats":
        ref = raw_ref or "repo:"
        if _HANDLE_PREFIX_RE.match(ref) and not _ANY_HANDLE_RE.fullmatch(ref):
            return None, []
        scope_val = opts.get("scope")
        if scope_val is not None and not isinstance(scope_val, str):
            return None, []
        if _RUN_HANDLE_RE.fullmatch(ref) and not scope_val:
            return "store", []
        return "path", [ref] + ([scope_val] if scope_val else [])

    if verb == "map":
        focus_val = opts.get("focus")
        if focus_val is not None and not isinstance(focus_val, str):
            return None, []
        targets = ([raw_ref] if raw_ref else []) + ([focus_val] if focus_val else [])
        return "path", targets

    if verb == "def":
        raw_target = opts.get("target") or raw_ref or ""
        if not isinstance(raw_target, str) or not raw_target:
            return None, []
        target = _def_target_path(raw_target)
        return ("path", [target]) if target is not None else (None, [])

    if verb == "refs":
        sym_val = opts.get("symbol")
        if sym_val is not None and not isinstance(sym_val, str):
            return None, []
        if sym_val and (
            sym_val.startswith(("ws:", "/", "~"))
            or ".." in sym_val.replace("\\", "/").split("/")
        ):
            return None, []
        path_val = opts.get("path")
        if path_val is not None and not isinstance(path_val, str):
            return None, []
        targets = ([raw_ref] if raw_ref else []) + ([path_val] if path_val else [])
        return "path", targets

    if verb == "q":
        pipeline = opts.get("pipeline")
        if not isinstance(pipeline, str) or not pipeline.strip():
            return None, []
        q_targets = _query_pipeline_targets(pipeline)
        if q_targets is None:
            return None, []
        return "path", ([raw_ref] if raw_ref else []) + q_targets

    return None, []


def _leaves_workspace(args: list[str], ws_root: str | None, cwd: str | None) -> bool:
    base = cwd or ws_root
    if not base:
        return True
    top = os.path.realpath(ws_root or base)
    for a in args:
        if a.startswith("-") or _ANY_HANDLE_RE.fullmatch(a):
            continue
        if _HANDLE_PREFIX_RE.match(a):
            return True  # a malformed handle: not a handle, and no path either
        if a.startswith("ws:"):
            return True  # another workspace
        path = a.split(":", 1)[1] if a.startswith("repo:") else a
        if not path:
            continue
        if ":" in path.split("/", 1)[0]:
            return True  # an unknown scheme: refuse rather than guess
        if path.startswith(("/", "~")) or ".." in path.replace("\\", "/").split("/"):
            return True
        real = os.path.realpath(os.path.join(base, path))
        if not (real == top or real.startswith(top.rstrip(os.sep) + os.sep)):
            return True
    return False


def _ctx_self_approved(payload: dict[str, Any], ws_root: str | None = None) -> bool:
    """See :data:`CTX_SELF_APPROVED_VERBS`. Bash: exactly one plain ctx call
    (:func:`_ctx_words`) that :func:`_is_ctx_invocation` also accepts (one
    place rejects assignment prefixes). MCP: the op of ctx's own tool."""
    try:
        from ctx import ccperm

        name = str(payload.get("tool_name") or payload.get("toolName") or "")
        ti = payload.get("tool_input") or payload.get("toolInput") or {}
        if _is_ctx_mcp_tool(name):
            if not isinstance(ti, dict):
                return False
            kind, args = _mcp_self_approved_target(ti, ws_root)
            if kind is None:
                return False
            command = None
        elif name == "Bash":
            # Blanks and newlines only: see _ctx_words on other whitespace.
            command = (_tool_command(payload) or "").strip(" \t\n")
            argv = ctx_command_words(command)
            if not argv or len(argv) < 2 or not _is_ctx_invocation(command, payload.get("cwd")):
                return False
            verb, args = argv[1], argv[2:]
            kind, args = _printed_read(verb, args)
            if kind is None:
                return False
        else:
            return False
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ws_root
        rules = ccperm.cached_rules(ws_root, cwd)
        if command is not None:
            verdict, _why = ccperm.refusal_verdict(command, payload, ws_root, rules=rules)
            if verdict != "none":
                return False
        if kind == "store":
            return True
        # Reads workspace paths: only where no visible Read rule could object.
        if rules.get("unknown") or rules.get("block_outside"):
            return False
        for rule in [*rules.get("deny", []), *rules.get("ask", [])]:
            parsed = ccperm.parse_rule(rule)
            if parsed is None or ccperm._tool_matches(parsed[0], "Read", glob=True):
                return False
        return not _leaves_workspace(args, ws_root, cwd)
    except Exception:
        return False


def claude_code_pre_tool_use_output(emitted: dict[str, Any], decision: Any) -> dict[str, Any]:
    """The one place every Claude Code PreToolUse answer passes through.

    On Claude Code an ``allow`` is emitted only for one of ctx's own
    read-only verbs (:data:`CTX_SELF_APPROVED_VERBS`), never with a
    rewritten input; the gate records it as ``_permission == "allow"``. Any other ``allow`` --
    whatever code produced it, now or merged later -- leaves with no
    decision: rewritten input and added context work without one, and the
    host then applies the user's rules and prompt exactly as without ctx.
    Live on 2.1.322, ``allow`` with rewritten input ran a command past the
    user's deny and ask rules; ``allow`` alone skipped the prompt for a call
    no rule covered (an MCP tool)."""
    try:
        hso = emitted.get("hookSpecificOutput") if isinstance(emitted, dict) else None
        if not isinstance(hso, dict) or hso.get("permissionDecision") != "allow":
            return emitted
        if (isinstance(decision, dict) and decision.get("_permission") == "allow"
                and "updatedInput" not in hso):  # R1: never allow with a rewrite
            return emitted
        hso = {k: v for k, v in hso.items()
               if k not in ("permissionDecision", "permissionDecisionReason")}
        if set(hso) <= {"hookEventName"}:
            return {}
        return {**emitted, "hookSpecificOutput": hso}
    except Exception:
        return {}


def _to_claude_code_schema(decision: dict[str, Any]) -> dict[str, Any]:
    """Translate the canonical decision into Claude Code's PreToolUse hook
    schema (hookSpecificOutput.permissionDecision: allow|deny|ask).

    Layer 2: a decision carrying a ``rewrite`` becomes a transparent input
    substitution — ``permissionDecision: "allow"`` with ``updatedInput``
    directly under ``hookSpecificOutput``, which replaces the tool's
    arguments before it runs (https://code.claude.com/docs/en/hooks)."""
    rewrite = decision.get("rewrite")
    permission = decision.get("_permission", "allow")
    if isinstance(rewrite, dict) and isinstance(rewrite.get("updatedInput"), dict):
        hso: dict[str, Any] = {
            "hookEventName": "PreToolUse",
            "updatedInput": rewrite["updatedInput"],
        }
        # R1: a rewritten input never carries a decision of ctx's.
        # No decision otherwise: the host applies its own rules and prompt.
        out = {"hookSpecificOutput": hso}
        _attach_context(out, decision, proceeds=True)
        return out
    if decision.get("decision", "allow") == "allow" and permission == "none":
        # No opinion: the host decides exactly as it would without ctx.
        # Advice for the model still travels, without a decision.
        out = {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}
        _attach_context(out, decision)
        return out if len(out["hookSpecificOutput"]) > 1 else {}
    mapping = {"allow": "allow", "deny": "deny", "force_ask": "ask"}
    out: dict[str, Any] = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": mapping.get(decision.get("decision", "allow"), "allow"),
        }
    }
    if decision.get("reason"):
        out["hookSpecificOutput"]["permissionDecisionReason"] = decision["reason"]
    _attach_context(out, decision)
    return out


def _attach_context(out: dict[str, Any], decision: dict[str, Any],
                    proceeds: bool = False) -> None:
    """Model-visible advisory text (``hookSpecificOutput.additionalContext``)
    for a call that proceeds: Claude Code presents it as a system reminder
    (observed, 2.1.322); Codex adds it as developer context (hooks reference).
    Only ever attached to a call that is allowed, or rewritten (``proceeds``:
    a canonical deny carrying a rewrite runs, in its rewritten form)."""
    note = decision.get("context")
    if isinstance(note, str) and note and (
            proceeds or decision.get("decision", "allow") == "allow"):
        out["hookSpecificOutput"]["additionalContext"] = note


def _to_codex_schema(decision: dict[str, Any]) -> dict[str, Any]:
    """Translate the canonical decision into Codex's PreToolUse schema.

    Codex accepts ``permissionDecision: allow`` only for an input rewrite that
    also supplies ``updatedInput``.  A normal pass-through therefore emits an
    empty JSON object.  Codex does not currently support ``ask`` at this hook,
    so a canonical ask degrades safely to a deny carrying the reason.
    """
    rewrite = decision.get("rewrite")
    if isinstance(rewrite, dict) and isinstance(rewrite.get("updatedInput"), dict):
        # Withheld. Codex accepts a rewrite only as `permissionDecision:
        # "allow"` with `updatedInput`, and its documentation does not
        # establish that its approval policy still applies to a call a hook
        # allowed (PermissionRequest is a separate event). On Claude Code the
        # same shape was shown live to skip the user's deny and ask rules.
        # So the original command runs as the model asked, under Codex's own
        # approval, and the PostToolUse gate bounds what it prints. Advice
        # still travels as context, without a decision.
        out = {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}
        _attach_context(out, decision, proceeds=True)
        return out if len(out["hookSpecificOutput"]) > 1 else {}

    raw = decision.get("decision", "allow")
    if raw in ("deny", "ask", "force_ask"):
        reason = str(decision.get("reason", "")).strip()
        if raw in ("ask", "force_ask") and not reason:
            reason = "ctx requires confirmation before this tool call"
        out: dict[str, Any] = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
            }
        }
        if reason:
            out["hookSpecificOutput"]["permissionDecisionReason"] = reason
        return out

    if decision.get("context"):
        # A pass-through that carries advice: no permissionDecision (Codex
        # accepts `allow` only with updatedInput), only the documented
        # additionalContext.
        advised: dict[str, Any] = {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}
        _attach_context(advised, decision)
        return advised
    return {}


# The Antigravity PreToolUse output contract (https://antigravity.google/docs/hooks,
# and observed live on agy 1.5.5):
#     {"decision": "allow"|"auto_approve"|"deny"|"ask"|"force_ask"|
#                  "deny_unless_prior_grant",
#      "reason": str?, "overwrite": {...}?, "permissionOverrides": [str]?}
# ``overwrite`` is merged (shallow, top level) into ``toolCall.args`` before
# the tool runs, and the result is prefixed "A pre-tool hook changed the
# arguments of this tool call before it ran. Changed: <keys>." A bare {} is
# read as a deny, so every path names a decision. This emitter sends only
# allow, deny and force_ask.
_AGY_PRE_DECISIONS = ("allow", "deny", "ask", "force_ask")
# "...; bounded to the first 240 lines." / "content grep bounded to 60 matches."
_APPLIED_BOUND_RE = re.compile(r"(;\s*|\s*content grep )?bounded to (the first )?\d+ (lines|matches)\.?")
_AGY_PRE_KEYS = ("decision", "reason", "overwrite", "permissionOverrides")


def _agy_overwrite(decision: dict[str, Any], payload: dict[str, Any] | None,
                   ws_root: str | None) -> dict[str, Any] | None:
    """The overwrite response for a rewrite this host will apply, else None.

    Only the changed arguments are sent (the host merges them). A shell
    command rewrite is checked against the user's own permission rules
    (ctx.agyperm): the host evaluates its rules on the rewritten ``ctx run``
    line, so without this a rule that pre-approves ctx would approve
    commands the user's rules ask about or deny.
    """
    rewrite = decision["rewrite"]
    p = payload or {}
    name = str(p.get("tool_name") or p.get("toolName") or "")
    if not can_rewrite_call("antigravity", name, p):
        return None
    original = p.get("tool_input") or p.get("toolInput") or {}
    if not isinstance(original, dict):
        original = {}
    overwrite = {k: v for k, v in rewrite["updatedInput"].items()
                 if k not in original or original[k] != v}
    if not overwrite:
        return None
    verdict, why = "allow", ""
    if "command" in rewrite:
        from ctx.agyperm import rewrite_verdict, steer_kept

        old_cmd = next((str(original[k]) for k in ("CommandLine", "command", "cmd")
                        if isinstance(original.get(k), str)), "")
        if decision.get("_steer") and not steer_kept(old_cmd, str(rewrite["command"])):
            # A re-aimed ctx command (_wait_steer) is not a capture wrapper:
            # the original is itself a ctx command, which 1.8 allowed as
            # typed (A-HOOK-4) and agy's own rules judge as typed. Where the
            # rewrite cannot be shown to keep the user's rules (a deny, an
            # ask or a lost allow rule, on either form), the steer is
            # dropped and the original goes out exactly as before: never a
            # question or a refusal of a call that ran without it.
            decision["_agy_sent"] = "unsteered"
            return _to_antigravity_schema(_unsteered(decision), payload, ws_root)
        verdict, why = rewrite_verdict(old_cmd, str(rewrite["command"]))
        if verdict == "deny":
            decision["_agy_sent"] = "deny"
            return {"decision": "deny", "reason": why}
    decision["_agy_sent"] = verdict
    reason = str(rewrite.get("reason", "")).strip()
    if why:
        reason = f"{why}\n{reason}".strip()
    out: dict[str, Any] = {"decision": verdict, "overwrite": overwrite}
    if reason:
        out["reason"] = reason
    return out


def _agy_ask_overwrite(decision: dict[str, Any],
                       payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """The ask of :func:`_attach_ask_capture` with its capture as the
    overwrite, else None. Never an allow: the user is asked as before. A
    deny rule of theirs that the original could match is answered here,
    because the host would judge it on the rewritten line."""
    command = decision.get("_ask_capture")
    p = payload or {}
    name = str(p.get("tool_name") or p.get("toolName") or "")
    if not isinstance(command, str) or not can_rewrite_call("antigravity", name, p):
        return None
    original = p.get("tool_input") or p.get("toolInput") or {}
    key = next((k for k in ("CommandLine", "command", "cmd")
                if isinstance(original, dict) and isinstance(original.get(k), str)), None)
    if key is None:
        return None
    from ctx.agyperm import rewrite_verdict

    verdict, why = rewrite_verdict(original[key], command)
    if verdict == "deny":
        decision["_agy_sent"] = "deny"
        return {"decision": "deny", "reason": why}
    decision["_agy_sent"] = "force_ask"
    reason = str(decision.get("reason") or "")
    reason = reason.split(", so the whole is put to you")[0].split(" If output may be large")[0]
    return {"decision": "force_ask", "overwrite": {key: command},
            "reason": f"{reason.rstrip('.')}. If you approve, the same command runs through ctx, "
                      "which bounds its output and gives it no keyboard input."}


def _apply_rewrite_bin(emitted: dict[str, Any]) -> dict[str, Any]:
    """Substitute bare leading ``ctx `` with ``CTX_REWRITE_BIN`` when set."""
    rewrite_bin = os.environ.get("CTX_REWRITE_BIN", "").strip()
    if not rewrite_bin or rewrite_bin == "ctx":
        return emitted
    quoted = shlex.quote(rewrite_bin)
    ow = emitted.get("overwrite")
    if isinstance(ow, dict):
        for key in ("CommandLine", "command"):
            cmd = ow.get(key)
            if isinstance(cmd, str) and cmd.startswith("ctx "):
                ow[key] = f"{quoted} {cmd[4:]}"
    reason = emitted.get("reason")
    if emitted.get("decision") == "deny" and isinstance(reason, str):
        emitted["reason"] = reason.replace("Re-run it as: ctx ", f"Re-run it as: {quoted} ")
    return emitted


def _to_antigravity_schema(decision: dict[str, Any], payload: dict[str, Any] | None = None,
                           ws_root: str | None = None) -> dict[str, Any]:
    """Layer 2 for the antigravity dialect.

    A decision carrying a ``rewrite`` becomes an argument ``overwrite`` where
    the host applies one (agy 1.5.4+, for the tools in
    ``ctx.governance.REWRITABLE``): the call runs once, bounded, with no
    extra turn. Anywhere else it degrades to a **deny whose reason names the
    contained command**, which keeps the birth gate intact at the cost of a
    turn. With no output substitution on this host (PostToolUse's only legal
    output is ``{}``), the pre-gate is the only enforcement point.
    """
    rewrite = decision.get("rewrite")
    if isinstance(rewrite, dict) and isinstance(rewrite.get("updatedInput"), dict):
        sent = _agy_overwrite(decision, payload, ws_root)
        if sent is not None:
            return _apply_rewrite_bin(sent)
        decision["_agy_sent"] = "deny"
        reason = str(rewrite.get("reason", "")).strip()
        cmd = str(rewrite.get("command", "")).strip()
        if cmd:
            sep = "" if (not reason or reason[-1] in ".!?;:") else "."
            reason = f"{reason}{sep} Re-run it as: {cmd}".strip()
        else:
            # A field rewrite (a Read `limit`, a Grep `head_limit`) words the
            # bound as already applied ("bounded to the first N lines"). Here
            # nothing was applied, so that claim is removed and the deny says
            # what to re-issue instead; the retrieval address stays.
            fields = rewrite.get("fields") or {}
            caps = " and ".join(f"{k}={fields[k]}" for k in fields
                                if isinstance(fields.get(k), int))
            reason = _APPLIED_BOUND_RE.sub(".", reason).replace("..", ".")
            reason = (f"{reason} Not applied: this host cannot rewrite this tool's "
                      f"arguments; re-issue the call with {caps or 'a bound'}.").strip()
        return _apply_rewrite_bin({"decision": "deny", "reason": reason or "run this through ctx"})
    asked = _agy_ask_overwrite(decision, payload)
    if asked is not None:
        return _apply_rewrite_bin(asked)
    raw = decision.get("decision", "allow")
    out: dict[str, Any] = {
        "decision": raw if raw in _AGY_PRE_DECISIONS else "allow",
    }
    for key in ("reason", "permissionOverrides"):
        if decision.get(key):
            out[key] = decision[key]
    return {k: v for k, v in out.items() if k in _AGY_PRE_KEYS}


#: The emission-governor nudge, verbatim. Named because the Rust shim
#: (native/ctx-hook-native) has to carry the same prose and the two must stay
#: byte-identical — tests/test_native_hook.py compares rendered output only
#: when the binary happens to be built, so
#: tests/test_cross_language_constants.py compares this template against the
#: Rust source directly. ADVISORY text: this is a PostToolUse nudge, never a
#: safety-class decision string (Rule 7).
EMISSION_NUDGE_TEMPLATE = (
    "CTX_EMISSION_GOVERNOR: session output ~{tokens} tokens "
    "(avg {per_turn}/turn). Output volume is the dominant "
    "cost+latency driver. Keep narration terse; cite coordinates "
    "(file:line, run:/span handles) instead of restating content."
)


#: Hook flavor -> the host id the relay addresses. Only Claude Code differs
#: (the hook dialect is ``claude-code``; the host in ``ctx.hosts`` is
#: ``claude``). Spelled here rather than imported because this module must
#: not import :mod:`ctx.hosts` on the hot path.
_RELAY_HOST = {"claude-code": "claude"}


def _relay_subscriber(flavor: str, payload: dict[str, Any]) -> str:
    """This harness's relay address: ``<host>:<session>``, or ``<host>``."""
    host = _RELAY_HOST.get(flavor, flavor)
    session = str(
        payload.get("session_id") or payload.get("sessionId") or ""
    ).strip()[:32]
    session = "".join(c for c in session if c.isalnum() or c in "._-")
    return f"{host}:{session}" if session else host


def _relay_drain(
    payload: dict[str, Any], flavor: str, stage: str, ws_root: str | None = None
) -> tuple[str, list[dict[str, Any]]]:
    """Take whatever the cross-harness relay has queued for this harness.

    Gated on the queue file existing so a workspace that never uses the relay
    pays one ``os.path.exists`` per tool call and imports nothing — the hot
    path is pinned by ``tests/test_hook_hot_path.py`` and this must not widen
    it. Fail-open in every direction: the relay is an advisory channel, and a
    corrupt or unreadable queue must degrade to silence rather than to a
    failed tool call.
    """
    try:
        root = ws_root if ws_root is not None else _resolve_workspace_root(payload)
        if not root:
            return "", []
        if not os.path.exists(session_reads_dir(root, "relay", "relay.jsonl")):
            return "", []
        from ctx import relay

        return relay.drain_quietly(root, _relay_subscriber(flavor, payload), stage=stage)
    except Exception:
        return "", []


def _emission_nudge(payload: dict[str, Any]) -> str | None:
    """Emission governor (mechanism B): the symmetric partner of the read
    budget. The proxy measures cumulative output tokens; when the session
    crosses a new pressure tier (``emission_nudge_tokens`` each, default
    20k) AND the per-request average is verbose, return a one-line nudge to
    inject after the tool result. Each tier nudges exactly once. Returns
    None (silence) in every other case — including any error."""
    try:
        workspace_root = _resolve_workspace_root(payload)
        if not workspace_root:
            return None
        doc = read_window_doc(workspace_root)
        cum_output = int(doc.get("cum_output") or 0)
        requests = int(doc.get("requests") or 0)
        if requests <= 0 or cum_output <= 0:
            return None
        policy = _load_guard_policy(workspace_root)
        step = max(1, int(policy.get("emission_nudge_tokens", EMISSION_NUDGE_TOKENS_DEFAULT)))
        tier = cum_output // step
        if tier < 1:
            return None
        per_request = cum_output / requests
        if per_request < 500:  # already terse: no nudge, ever
            return None
        from ctx.engagement import claim_emission_tier

        if not claim_emission_tier(workspace_root, tier):
            return None
        return EMISSION_NUDGE_TEMPLATE.format(
            tokens=f"{cum_output:,}", per_turn=f"{per_request:.0f}"
        )
    except Exception:
        return None


# Navigation governor (docs/CALL-GRAPH): the impact benchmark proved that a
# capable model, asked for a transitive call graph, hand-traces it with grep —
# undercounting 18x (22 vs the true 399) or failing outright — even when
# `ctx impact` is built and taught. Teaching is ignored; forcing backfires
# (rtk bash-only failed). The measured-correct middle path: detect the
# dominated pattern (repeated grep for bare identifiers = hand-tracing calls)
# and price the better verb at the point of friction, exactly once.
_IDENT_RE = re.compile(r"^[A-Za-z_]\w{2,}$")
_GREP_PROGS = ("grep", "rg", "egrep", "ag", "ack")
_NAV_THRESHOLD = 3  # bare-identifier greps before the nudge fires


def _grep_symbol(command: str) -> str | None:
    """If ``command`` is a grep/rg searching for a bare identifier (the
    signature of tracing a symbol's call sites), return that identifier."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    argv = _unwrap(argv)
    if not argv or os.path.basename(argv[0]) not in _GREP_PROGS:
        return None
    for a in argv[1:]:
        if a.startswith("-"):
            continue
        term = a.strip("'\"")
        # A bare identifier — not a regex, not a path — is a symbol trace.
        if _IDENT_RE.match(term):
            return term
        return None  # first positional is the pattern; if not an ident, skip
    return None


def _search_symbol(tool: str, ti: dict[str, Any]) -> str | None:
    """The bare identifier this tool call is tracing, from EITHER search path.

    Two paths reach here, and for a long time only one was inspected. A shell
    ``grep``/``rg`` arrives as a command string that has to be parsed. The
    host's own search tool (Claude Code ``Grep``, and the same shape elsewhere)
    arrives as a structured ``pattern`` and needs no parsing at all — and it is
    the DEFAULT path, so on a navigation-heavy repository it is most of the
    population. The PostToolUse matcher already routed those events here; the
    governor then discarded them for not being Bash, and the call-graph verbs
    were never offered to an agent that never shelled out.
    """
    if "bash" in tool or "command" in tool:
        for k in ("command", "Command", "CommandLine", "cmd"):
            if isinstance(ti.get(k), str):
                return _grep_symbol(ti[k])
        return None
    # Structured search tools: the pattern is already isolated, so apply the
    # same bare-identifier test the command parser applies to its first
    # positional. A regex or a multi-word phrase is not symbol-tracing.
    if "grep" in tool or "search" in tool:
        for k in ("pattern", "Pattern", "query", "Query", "regex"):
            v = ti.get(k)
            if isinstance(v, str):
                term = v.strip("'\"")
                return term if _IDENT_RE.match(term) else None
    return None


def _navigation_nudge(payload: dict[str, Any]) -> str | None:
    """Fire once when the session has traced >= _NAV_THRESHOLD distinct bare
    identifiers — the hand-traced-call-graph pattern — whether it did so with a
    shell grep or with the host's own search tool. Fail-open."""
    try:
        tool = str(payload.get("tool_name") or payload.get("toolName") or "").lower()
        ti = payload.get("tool_input") or payload.get("toolInput") or {}
        if not isinstance(ti, dict):
            return None
        if _gov.is_mcp(tool, payload):
            return None  # an MCP server's search_* is not hand-tracing code
        symbol = _search_symbol(tool, ti)
        if not symbol:
            return None
        workspace_root = _resolve_workspace_root(payload)
        if not workspace_root:
            return None
        from ctx.engagement import note_symbol_grep

        distinct, fired = note_symbol_grep(workspace_root, symbol)
        if fired or distinct < _NAV_THRESHOLD:
            return None
        return (
            f"CTX_NAV_GOVERNOR: you have grepped for {distinct} distinct symbols "
            "— that is hand-tracing a call graph, which grep computes "
            "unreliably (transitive closure is easy to undercount). One call "
            "gives the exact graph: `ctx callers <sym>` (direct) or "
            f"`ctx impact <sym>` (transitive blast radius, e.g. `ctx impact {symbol}`)."
        )
    except Exception:
        return None


def _record_edit_outcome(payload: dict[str, Any], flavor: str) -> None:
    """Record what happened to the host's own edit. Observation only, fail-open.

    ``_tool_kind`` has always classified Edit/Write/MultiEdit, and PreToolUse
    has always allowed them through -- so this hook watched every edit an agent
    made and never once looked at whether it landed. That is the one number
    needed to decide whether repairing failed edits is worth building, and it
    did not exist.

    Deliberately here rather than in the PreToolUse path: only the *result*
    says whether the needle matched, matched twice, or matched nothing, and
    only PostToolUse carries a result. Hosts whose contract has no PostToolUse
    payload (Antigravity) contribute nothing, which is why the summary reports
    which hosts it heard from instead of implying it heard from all of them.
    """
    tool = str(payload.get("tool_name") or payload.get("toolName") or "")
    if _tool_kind(tool, flavor, payload) != "edit":
        return
    workspace_root = _resolve_workspace_root(payload)
    if not workspace_root:
        return
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    ti = ti if isinstance(ti, dict) else {}
    failure = payload.get("hook_event_name") == "PostToolUseFailure"
    tr = payload.get("tool_response")
    if tr is None:
        tr = payload.get("toolResponse")
    if failure:
        # PostToolUseFailure carries the failure text as `error`, which is
        # the same text the model sees for the failed call.
        stdout, stderr = str(payload.get("error") or ""), ""
    else:
        stdout, stderr = _normalize_tool_response(tr)
    is_error = True if failure else None
    if isinstance(payload.get("is_error"), bool):
        is_error = payload["is_error"]
    if isinstance(tr, dict) and isinstance(tr.get("is_error"), bool):
        is_error = tr["is_error"]

    from ctx.edit_outcomes import append_edit_outcome, classify, resolve_model

    # Claude Code fires PostToolUse only for a tool that succeeded (failures
    # arrive as PostToolUseFailure), and its edit results are structured
    # objects carrying the whole original file -- whose text must not be
    # scanned for failure wording. A success-shaped result there is applied.
    if (
        flavor == "claude-code" and not failure and is_error is not True
        and isinstance(tr, dict) and ("filePath" in tr or "notebook_path" in tr)
    ):
        outcome = "applied"
    else:
        outcome = classify(f"{stdout}\n{stderr}", is_error=is_error)

    def _pick(*keys: str) -> str:
        for key in keys:
            value = ti.get(key)
            if isinstance(value, str):
                return value
        return ""

    transcript = payload.get("transcript_path") or payload.get("transcriptPath")
    append_edit_outcome(
        workspace_root,
        tool=tool,
        outcome=outcome,
        path=_pick("file_path", "filePath", "path", "target_file") or None,
        # Lengths only. The strings themselves are the edit's content, and a
        # ledger that quotes them stops being safe to attach to a receipt.
        old_len=len(_pick("old_string", "oldString", "old_str")),
        new_len=len(_pick("new_string", "newString", "new_str", "content")),
        flavor=flavor,
        # Which model made the edit: CTX_MODEL when a launcher set it (ctx
        # orchestrate does), else the transcript's last named model, else
        # "unknown". The format is derived from the tool name inside.
        model=resolve_model(
            transcript_path=transcript if isinstance(transcript, str) else None
        ),
    )


_APPLY_PATCH_PATH_RE = re.compile(
    r"^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s+(.+?)\s*$", re.MULTILINE
)


def _hook_session_id(payload: dict[str, Any]) -> str:
    raw = (
        payload.get("session_id")
        or payload.get("conversation_id")
        or payload.get("conversationId")
        or "default"
    )
    return str(raw).strip() or "default"


def _edit_target_paths(payload: dict[str, Any]) -> list[str]:
    """Extract target file path(s) from a native edit tool payload (deduped, <= 16)."""
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    if not isinstance(ti, dict):
        return []
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str):
            p = val.strip()
            if p and p not in seen and len(found) < 16:
                seen.add(p)
                found.append(p)

    for key in (
        "file_path",
        "filePath",
        "path",
        "target_file",
        "TargetFile",
        "AbsolutePath",
        "notebook_path",
    ):
        _add(ti.get(key))

    tr = payload.get("tool_response")
    if tr is None:
        tr = payload.get("toolResponse")
    if isinstance(tr, dict):
        for key in ("filePath", "file_path", "notebook_path"):
            _add(tr.get(key))

    for patch_key in ("patch", "input", "patchText"):
        patch_val = ti.get(patch_key)
        if isinstance(patch_val, str) and "*** " in patch_val:
            for match in _APPLY_PATCH_PATH_RE.finditer(patch_val):
                _add(match.group(1))
    return found


def _post_edit_diag_enabled(policy: dict[str, Any]) -> bool:
    if os.environ.get("CTX_POST_EDIT_DIAGNOSTICS", "").strip().lower() in {
        "0",
        "off",
        "false",
        "no",
    }:
        return False
    return bool(policy.get("post_edit_diagnostics", True))


_EXPLORE_CODE_EXTS = frozenset({
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".kt", ".rb", ".php", ".c", ".h",
    ".cpp", ".cc", ".hpp", ".hh", ".cs", ".swift", ".scala",
    ".lua", ".sh", ".bash",
})


def _read_diff_dedup_enabled(policy: dict[str, Any]) -> bool:
    if os.environ.get("CTX_READ_DIFF_DEDUP", "").strip().lower() in {
        "0",
        "off",
        "false",
        "no",
    }:
        return False
    return bool(policy.get("read_diff_dedup", True))


def _exploration_lsp_enabled(policy: dict[str, Any]) -> bool:
    if os.environ.get("CTX_LSP", "").strip().lower() in {
        "0",
        "off",
        "false",
        "no",
    }:
        return False
    env_val = os.environ.get("CTX_EXPLORATION_LSP", "").strip().lower()
    if env_val in {"0", "off", "false", "no"}:
        return False
    if env_val in {"1", "on", "true", "yes"}:
        return True
    return bool(policy.get("exploration_lsp", True))


def _capture_pre_edit_baselines(
    payload: dict[str, Any], workspace_root: str | None, policy: dict[str, Any]
) -> None:
    """Capture pre-edit snapshots & warm cached LSP diagnostics before a native edit."""
    diag_on = _post_edit_diag_enabled(policy)
    dedup_on = _read_diff_dedup_enabled(policy)
    if not workspace_root or (not diag_on and not dedup_on):
        return
    paths = _edit_target_paths(payload)
    if not paths:
        return
    import time

    from ctx.edit_delta import capture_pre_edit
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    session_id = _hook_session_id(payload)
    ws = resolve_workspace(workspace_root)
    ti = payload.get("tool_input") or payload.get("toolInput")
    old_hint: str | None = None
    new_hint: str | None = None
    if isinstance(ti, dict) and len(paths) == 1:
        for k in ("old_string", "oldString", "TargetContent"):
            v = ti.get(k)
            if isinstance(v, str) and v:
                old_hint = v
                break
        for k in ("new_string", "newString", "ReplacementContent", "content", "CodeContent"):
            v = ti.get(k)
            if isinstance(v, str):
                new_hint = v
                break
    store = Store(
        ws.workspace_id,
        retention_days=ws.config.store.retention_days,
        workspace_root=ws.root,
    )
    deadline = time.monotonic() + 0.6
    try:
        for p in paths:
            rem = deadline - time.monotonic()
            capture_pre_edit(
                ws.root,
                p,
                session_id=session_id,
                store=store,
                ws=ws,
                lsp_timeout=min(0.25, rem) if (diag_on and rem > 0.05) else 0.0,
                old_text=old_hint,
                new_text=new_hint,
            )
    finally:
        store.close()


def _bump_explore_edit_epoch(workspace_root: str, session_id: str) -> None:
    try:
        if os.path.isfile(session_reads_dir(workspace_root, "explore-lsp.json")):
            from ctx import explore_lsp

            explore_lsp.bump_edit_epoch(workspace_root, session_id)
    except Exception:  # fail-open: edit epoch invalidation is advisory
        pass


def _post_edit_delta_context(payload: dict[str, Any], flavor: str) -> str | None:
    """Run post-edit diagnostic delta + 1-hop caller impact on a native edit.

    Always updates the session read ledger on successful edits when
    ``read_diff_dedup`` is enabled, even if ``post_edit_diagnostics`` is off;
    returns compact ``additionalContext`` text only when actionable (0 bytes
    when clean or diagnostics disabled).
    """
    tool = str(payload.get("tool_name") or payload.get("toolName") or "")
    if _tool_kind(tool, flavor, payload) != "edit":
        return None
    if payload.get("hook_event_name") == "PostToolUseFailure":
        return None
    tr = payload.get("tool_response")
    if tr is None:
        tr = payload.get("toolResponse")
    is_error = bool(
        payload.get("is_error")
        or payload.get("isError")
        or (isinstance(tr, dict) and (tr.get("is_error") or tr.get("isError")))
    )
    if is_error:
        return None
    workspace_root = _resolve_workspace_root(payload)
    if not workspace_root:
        return None
    paths = _edit_target_paths(payload)
    if not paths:
        return None
    session_id = _hook_session_id(payload)
    _bump_explore_edit_epoch(workspace_root, session_id)
    policy = _load_guard_policy(workspace_root)
    diag_on = _post_edit_diag_enabled(policy)
    dedup_on = _read_diff_dedup_enabled(policy)
    if not diag_on and not dedup_on:
        return None

    import hashlib
    import time

    from ctx.edit_delta import consume_post_edit
    from ctx.read_delta import MAX_SNAPSHOT_BYTES, SessionReadLedger, safe_workspace_rel
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(workspace_root)
    rels = [r for p in paths if (r := safe_workspace_rel(ws.root, p, ws=ws)) is not None]
    if not rels:
        return None
    store = Store(
        ws.workspace_id,
        retention_days=ws.config.store.retention_days,
        workspace_root=ws.root,
    )
    def _record_ledger_only(target_rels: list[str]) -> None:
        ledger = SessionReadLedger(ws.root, session_id=session_id, ws=ws)
        for rel in target_rels:
            target = ws.root / rel
            if not target.is_file():
                continue
            try:
                if target.stat().st_size > MAX_SNAPSHOT_BYTES:
                    continue
                after_bytes = target.read_bytes()
            except OSError:
                continue
            after_sha = hashlib.sha256(after_bytes).hexdigest()
            after_blob_ref = "blob:" + store.put_blob(after_bytes)
            total_lines = (
                len(after_bytes.decode("utf-8", "replace").splitlines())
                if b"\x00" not in after_bytes[:8192]
                else 0
            )
            ledger.note_edit(
                rel,
                after_sha256=after_sha,
                after_blob_ref=after_blob_ref,
                total_lines=total_lines,
                ws=ws,
            )

    notes: list[str] = []
    try:
        if not diag_on:
            _record_ledger_only(rels)
            return None

        deadline = time.monotonic() + 1.2
        for idx, rel in enumerate(rels):
            rem = deadline - time.monotonic()
            if rem <= 0.05:
                if dedup_on:
                    _record_ledger_only(rels[idx:])
                break
            res = consume_post_edit(
                ws.root,
                rel,
                session_id=session_id,
                store=store,
                ws=ws,
                changed_paths=rels,
                lsp_timeout=min(0.5, rem),
                warm_only=True,
                warm_background=True,
                update_read_ledger=dedup_on,
            )
            if res is not None and res.additional_context:
                notes.append(res.additional_context)
    finally:
        store.close()
    if not notes or flavor not in ("claude-code", "codex"):
        return None
    return "\n".join(notes)


def _explore_lsp_context(payload: dict[str, Any], flavor: str) -> str | None:
    """Pre-warm LSP on Read/Grep and inject compact semantic context when warm."""
    if payload.get("hook_event_name") == "PostToolUseFailure":
        return None
    tr = _tool_response(payload)
    is_error = bool(
        payload.get("is_error")
        or payload.get("isError")
        or (isinstance(tr, dict) and (tr.get("is_error") or tr.get("isError")))
    )
    if is_error:
        return None
    tool = str(payload.get("tool_name") or payload.get("toolName") or "")
    if not tool:
        return None
    tool_lower = tool.lower()
    if _gov.is_mcp(tool_lower, payload):
        return None
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    if not isinstance(ti, dict):
        return None
    symbol = _search_symbol(tool_lower, ti)
    kind = "search" if symbol else _tool_kind(tool, flavor, payload)
    if not symbol and kind != "read":
        return None

    path: str | None = None
    start_line = 1
    end_line: int | None = None
    file_dict: dict[str, Any] | None = None
    if not symbol:
        path, start_line, end_line, file_dict = _extract_read_coords(payload, tr)
        if not path or os.path.splitext(path)[1].lower() not in _EXPLORE_CODE_EXTS:
            return None

    workspace_root = _resolve_workspace_root(payload)
    if not workspace_root:
        return None
    policy = _load_guard_policy(workspace_root)
    if not _exploration_lsp_enabled(policy):
        return None

    session_id = _hook_session_id(payload)
    card: str | None = None
    if symbol:
        try:
            from ctx import task_context

            task_context.note_working_set(workspace_root, symbols=(symbol,))
        except Exception:  # fail-open: working-set update is advisory
            pass
        stdout, _ = _normalize_tool_response(tr)
        from ctx import explore_lsp

        card = explore_lsp.enrich_grep(
            workspace_root,
            symbol,
            tool_input=ti,
            tool_response=tr,
            stdout=stdout,
            session_id=session_id,
        )
    else:
        assert path is not None
        content = (
            file_dict["content"]
            if file_dict is not None and isinstance(file_dict.get("content"), str)
            else _normalize_tool_response(tr)[0]
        )
        from ctx import explore_lsp

        card = explore_lsp.enrich_read(
            workspace_root,
            path,
            start_line=start_line,
            end_line=end_line,
            content=content,
            session_id=session_id,
        )

    if not card:
        return None
    if flavor in ("claude-code", "codex"):
        return card
    if flavor == "antigravity":
        from ctx import explore_lsp

        explore_lsp.stage_ephemeral(workspace_root, session_id, card)
    return None


def _extract_read_coords(
    payload: dict[str, Any], tr: Any
) -> tuple[str | None, int, int | None, dict[str, Any] | None]:
    """Return ``(path, start_line, end_line, claude_file_dict)`` for a Read call."""
    f = _read_text_file(tr)
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    ti = ti if isinstance(ti, dict) else {}
    path: str | None = None
    if f is not None and isinstance(f.get("filePath"), str) and f["filePath"]:
        path = f["filePath"]
    else:
        for key in ("file_path", "filePath", "AbsolutePath", "TargetFile", "path", "Path"):
            val = ti.get(key)
            if isinstance(val, str) and val:
                path = val
                break
    start_line = 1
    end_line: int | None = None
    if f is not None:
        sl = f.get("startLine")
        if isinstance(sl, int) and not isinstance(sl, bool) and sl >= 1:
            start_line = sl
        nl = f.get("numLines")
        if isinstance(nl, int) and not isinstance(nl, bool) and nl >= 1:
            end_line = start_line + nl - 1
    else:
        for key in ("offset", "StartLine", "start_line"):
            sl = ti.get(key)
            if isinstance(sl, int) and not isinstance(sl, bool) and sl >= 1:
                start_line = sl
                break
        el = ti.get("EndLine") or ti.get("end_line")
        if isinstance(el, int) and not isinstance(el, bool) and el >= start_line:
            end_line = el
        else:
            lim = ti.get("limit")
            if isinstance(lim, int) and not isinstance(lim, bool) and lim >= 1:
                end_line = start_line + lim - 1
    return path, start_line, end_line, f


def _try_read_delta(
    payload: dict[str, Any],
    flavor: str,
    tr: Any,
    stdout: str,
    ws_root: str | None,
    policy: dict[str, Any],
    can_substitute: bool,
    threshold: int,
    reserve: int,
    *,
    is_error: bool,
    over_budget: bool,
    window: dict[str, Any] | None,
) -> tuple[str | None, bool]:
    """Attempt lossless diff-since-last-read / unchanged-read dedup on Read.

    Returns ``(replacement_text_or_None, recorded_in_ledger)``.
    When ``over_budget`` is True and the session has no prior ledger entry for
    this file, defers recording until ``_fit_read_window`` determines the exact
    delivered line range so paginated reads are never mis-recorded.
    """
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "")
    if (
        is_error
        or not ws_root
        or _tool_kind(tool_name, flavor, payload) != "read"
        or not _read_diff_dedup_enabled(policy)
        or str(policy.get("mode")) == "advisory"
    ):
        return None, False
    path_str, start_line, end_line, f = _extract_read_coords(payload, tr)
    if not path_str:
        return None, False
    # Claude Code Read must match its text file shape so we never touch media.
    if flavor == "claude-code" and f is None:
        return None, False

    from ctx.read_delta import MAX_SNAPSHOT_BYTES, SessionReadLedger, safe_workspace_rel
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(ws_root)
    rel = safe_workspace_rel(ws.root, path_str, ws=ws)
    if rel is None:
        return None, False
    target = ws.root / rel
    if not target.is_file():
        return None, False
    try:
        if target.stat().st_size > MAX_SNAPSHOT_BYTES:
            return None, False
    except OSError:
        return None, False

    session_id = _hook_session_id(payload)
    ledger = SessionReadLedger(ws.root, session_id=session_id, ws=ws)
    if over_budget:
        entry = ledger.get_entry(rel, safe_rel_validated=True)
        if entry is None:
            return None, False
        if int(entry.get("editCountSinceRead", 0)) <= 0:
            ranges = entry.get("ranges") or []
            if end_line is not None:
                covered = any(
                    isinstance(r, (list, tuple))
                    and len(r) == 2
                    and int(r[0]) <= start_line
                    and int(r[1]) >= end_line
                    for r in ranges
                )
                if not covered:
                    return None, False
            elif not ranges:
                return None, False

    try:
        raw_bytes = target.read_bytes()
    except OSError:
        return None, False
    if b"\x00" in raw_bytes[:8192]:
        return None, False
    try:
        disk_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None, False

    disk_lines = disk_text.splitlines()
    eff_end = end_line if end_line is not None else max(1, len(disk_lines))
    # Verify tool_response actually reflects the disk slice (avoid synthetic mismatch).
    seen_text = f["content"] if f is not None else stdout
    if seen_text.splitlines() != disk_lines[start_line - 1 : eff_end]:
        return None, False

    if over_budget:
        entry = ledger.get_entry(rel, safe_rel_validated=True)
        if entry is None:
            return None, False
        ranges = entry.get("ranges") or []
        covered = any(
            isinstance(r, (list, tuple))
            and len(r) == 2
            and int(r[0]) <= start_line
            and int(r[1]) >= eff_end
            for r in ranges
        )
        if not covered and int(entry.get("editCountSinceRead", 0)) <= 0:
            return None, False

    import hashlib

    from ctx.read_delta import DEFAULT_MIN_SAVINGS_BYTES, DEFAULT_UNCHANGED_MIN_BYTES

    if not over_budget and len(raw_bytes) < DEFAULT_MIN_SAVINGS_BYTES * 2:
        return None, False

    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    if not over_budget and len(raw_bytes) < DEFAULT_UNCHANGED_MIN_BYTES:
        prior = ledger.get_entry(rel, safe_rel_validated=True)
        if (
            isinstance(prior, dict)
            and int(prior.get("editCountSinceRead", 0)) == 0
            and prior.get("blobRef")
            and prior.get("lastReadSha256") == raw_sha
        ):
            prior_ranges = prior.get("ranges") or []
            if any(
                isinstance(r, (list, tuple))
                and len(r) == 2
                and int(r[0]) <= start_line
                and int(r[1]) >= eff_end
                for r in prior_ranges
            ):
                return None, True

    store = Store(
        ws.workspace_id,
        retention_days=ws.config.store.retention_days,
        workspace_root=ws.root,
    )
    try:
        res = ledger.maybe_diff_read(
            store,
            ws,
            rel,
            current_text=disk_text,
            start_line=start_line,
            end_line=eff_end,
            record_on_miss=not over_budget,
            record_on_hit=False,
            safe_rel_validated=True,
        )
    finally:
        store.close()

    def _commit_read(blob_ref: str | None) -> None:
        ledger.record_read(
            rel,
            sha256=hashlib.sha256(raw_bytes).hexdigest(),
            blob_ref=blob_ref,
            total_lines=len(disk_lines),
            start_line=start_line,
            end_line=eff_end,
            ws=ws,
            safe_rel_validated=True,
        )

    if res is None:
        return None, not over_budget
    if not can_substitute:
        if not over_budget:
            _commit_read(res.blob_ref)
            return None, True
        return None, False

    budget = threshold - max(0, reserve)
    if flavor == "claude-code" and f is not None and isinstance(tr, dict):
        shaped = dict(
            tr,
            file=dict(
                f,
                content=res.rendered,
                numLines=max(1, len(res.rendered.splitlines())),
            ),
        )
        if _jsize(shaped) > budget:
            if not over_budget:
                _commit_read(res.blob_ref)
                return None, True
            return None, False
        _commit_read(res.blob_ref)
        if window is not None:
            _settle_window_charge(payload, ws_root, policy, res.rendered_bytes)
        _GATE_STATS["window"] = (shaped, None)
        _GATE_STATS["decision"] = f"read_delta_{res.kind}"
        _GATE_STATS["handle"] = f"ctx get {res.blob_ref}"
        return res.rendered, True

    if res.rendered_bytes > budget:
        if not over_budget:
            _commit_read(res.blob_ref)
            return None, True
        return None, False
    _commit_read(res.blob_ref)
    _GATE_STATS["decision"] = f"read_delta_{res.kind}"
    _GATE_STATS["handle"] = f"ctx get {res.blob_ref}"
    return res.rendered, True


def _record_fitted_read(
    payload: dict[str, Any],
    ws_root: str | None,
    policy: dict[str, Any],
    fitted_value: Any,
) -> None:
    """Record the exact line range delivered by ``_fit_read_window`` in SessionReadLedger."""
    if not ws_root or not _read_diff_dedup_enabled(policy):
        return
    f = _read_text_file(fitted_value)
    if f is None:
        return
    path_str = f.get("filePath")
    if not isinstance(path_str, str) or not path_str:
        return
    start_line = f.get("startLine")
    num_lines = f.get("numLines")
    if (
        not isinstance(start_line, int)
        or isinstance(start_line, bool)
        or start_line < 1
        or not isinstance(num_lines, int)
        or isinstance(num_lines, bool)
        or num_lines < 1
    ):
        return
    import hashlib

    from ctx.read_delta import MAX_SNAPSHOT_BYTES, SessionReadLedger, safe_workspace_rel
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(ws_root)
    rel = safe_workspace_rel(ws.root, path_str, ws=ws)
    if rel is None:
        return
    target = ws.root / rel
    if not target.is_file():
        return
    try:
        if target.stat().st_size > MAX_SNAPSHOT_BYTES:
            return
        raw_bytes = target.read_bytes()
    except OSError:
        return
    if b"\x00" in raw_bytes[:8192]:
        return
    try:
        disk_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return
    store = Store(
        ws.workspace_id,
        retention_days=ws.config.store.retention_days,
        workspace_root=ws.root,
    )
    try:
        blob_ref = "blob:" + store.put_blob(raw_bytes)
        ledger = SessionReadLedger(ws.root, session_id=_hook_session_id(payload), ws=ws)
        ledger.record_read(
            rel,
            sha256=hashlib.sha256(raw_bytes).hexdigest(),
            blob_ref=blob_ref,
            total_lines=len(disk_text.splitlines()),
            start_line=start_line,
            end_line=start_line + num_lines - 1,
            ws=ws,
        )
    finally:
        store.close()


def _normalize_tool_response(tr: Any) -> tuple[str, str]:
    """Reduce any tool_response shape to ``(stdout, stderr)`` text.

    Handles the shapes a PostToolUse result actually arrives in: a plain
    string; a list of ``{type,text}`` content blocks (MCP / Claude tool
    results); a ``{content: [...]}`` wrapper; a ``{stdout, stderr}`` capture;
    else a canonical JSON dump (so the JSON profile can still fire)."""
    if isinstance(tr, str):
        return tr, ""
    if isinstance(tr, list):
        # Collapse to text ONLY when EVERY block is a text block. If any block
        # is non-text (image / resource / audio), the joined text would
        # silently drop it — and since this text is exactly what gets
        # persisted, that would violate lossless-on-disk (the dropped block
        # would be unrecoverable via `ctx get`). Serialize the whole structure
        # instead so the artifact is complete.
        if tr and all(isinstance(b, dict) and isinstance(b.get("text"), str) for b in tr):
            return "\n".join(b["text"] for b in tr), ""
        return json.dumps(tr, ensure_ascii=False, sort_keys=True), ""
    if isinstance(tr, dict):
        text = _native_result_text(tr)
        if text is not None:
            return text, ""
        if isinstance(tr.get("content"), list):
            return _normalize_tool_response(tr["content"])
        if isinstance(tr.get("stdout"), str):
            return tr["stdout"], tr.get("stderr") if isinstance(tr.get("stderr"), str) else ""
        if isinstance(tr.get("text"), str):
            return tr["text"], ""
    return json.dumps(tr, ensure_ascii=False, sort_keys=True), ""


#: Claude Code's text-Read result: ``{"type": "text", "file": {...}}``.
_READ_FILE_KEYS = frozenset({"filePath", "content", "numLines", "startLine", "totalLines"})
#: Claude Code's Grep (``mode``: content / files_with_matches / count) and
#: Glob results: a ``filenames`` list plus counters, and for Grep's content
#: and count modes the matched text in ``content``.
_LISTING_KEYS = frozenset({"mode", "filenames", "content", "numFiles", "numLines",
                           "numMatches", "durationMs", "truncated", "appliedLimit",
                           "appliedOffset"})


def _read_text_file(tr: Any) -> dict[str, Any] | None:
    """The ``file`` object of a text Read result, or None for any other shape."""
    if not (isinstance(tr, dict) and tr.get("type") == "text" and set(tr) <= {"type", "file"}):
        return None
    f = tr.get("file")
    if isinstance(f, dict) and isinstance(f.get("content"), str) and set(f) <= _READ_FILE_KEYS:
        return f
    return None


def _native_result_text(tr: dict[str, Any]) -> str | None:
    """The text a native tool's structured result carries, or None.

    Only shapes whose every key is accounted for: a text Read (the file's
    lines, exactly as read) and a Grep/Glob listing (the matched text, or the
    file names one per line; the counters beside them are derivable from it).
    Measuring and storing the JSON wrapper instead made a 240-line Read count
    as one 18 KB string and come back from ``ctx get`` JSON-escaped."""
    f = _read_text_file(tr)
    if f is not None:
        return f["content"]
    if set(tr) <= _LISTING_KEYS and isinstance(tr.get("filenames"), list) \
            and all(isinstance(x, str) for x in tr["filenames"]):
        # Only when the text says everything: no truncation or paging flag
        # (the stored copy would lose that the listing is partial), and
        # never a content string beside a non-empty file list.
        if any(tr.get(k) for k in ("truncated", "appliedLimit", "appliedOffset")):
            return None
        if tr.get("mode") in ("content", "count") and isinstance(tr.get("content"), str):
            return None if tr["filenames"] else tr["content"]
        if not isinstance(tr.get("content"), str) or not tr["content"]:
            return "\n".join(tr["filenames"])
    return None


def _tool_command(payload: dict[str, Any]) -> str | None:
    """Return the shell command attached to a command-tool event, if any."""
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    if not isinstance(ti, dict):
        return None
    for key in ("CommandLine", "command", "Command", "cmd"):
        value = ti.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _command_argv(command: str | None) -> list[str] | None:
    """Losslessly recover argv only for a simple, non-shell expression."""
    if not command or _SHELL_META_RE.search(command):
        return None
    try:
        argv = shlex.split(command)
        return argv or None
    except ValueError:
        return None


def _coerce_text(value: Any) -> str:
    """Last-resort text for a tool_response shape ``_normalize_tool_response``
    could not handle. Never raises; returns "" only if even ``repr`` fails."""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=repr)
    except Exception:
        pass
    try:
        return repr(value)
    except Exception:
        return ""


def _gate_failure_digest(
    ws_root: str | None,
    tool_name: str,
    stdout: str,
    stderr: str,
    exc: BaseException,
) -> str:
    """The bounded stand-in emitted when the emission gate itself breaks.

    Fail-CLOSED contract: over-budget raw bytes never reach the model just
    because gate code has a bug. The content is not discarded either — it is
    retained and named by a handle, in descending order of fidelity:

    1. the artifact store (``ctx get blob:<id>`` — the normal retrieval path);
    2. a spill file under ``<ws>/.ctx-session-reads/gate-fallback/`` when the
       store itself is the thing that broke;
    3. nothing retained — then the excerpt below is all that survives, and the
       digest says so plainly rather than implying a handle that does not work.

    Every step is individually guarded: this function is the net, so it must
    not add a new way to fail. Cost is bounded (one hash, one write).
    """
    raw = stdout if not stderr else (stdout + ("\n" if stdout else "") + stderr)
    data = raw.encode("utf-8", "replace")
    nbytes = len(data)
    handle: str | None = None

    try:
        from ctx.store import Store
        from ctx.workspace import resolve_workspace

        ws = resolve_workspace(ws_root or ".")
        blob = Store(
            ws.workspace_id, retention_days=ws.config.store.retention_days
        ).put_blob(data)
        handle = f"ctx get blob:{blob[:12]}"
    except Exception as inner:
        _note_guard_failure(ws_root, op="emission_gate", stage="fallback-store", exc=inner)

    if handle is None and ws_root:
        try:
            import hashlib

            spill_dir = session_reads_dir(ws_root, _GATE_FALLBACK_DIR)
            os.makedirs(spill_dir, mode=0o700, exist_ok=True)
            name = hashlib.sha256(data).hexdigest()[:12] + ".txt"
            path = os.path.join(spill_dir, name)
            if not os.path.exists(path):
                tmp = path + f".{os.getpid()}.tmp"
                with open(tmp, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, path)
            ws_prefix = ws_root.rstrip(os.sep) + os.sep
            shown = path[len(ws_prefix):] if path.startswith(ws_prefix) else path
            handle = "read " + shown
        except Exception as inner:
            _note_guard_failure(ws_root, op="emission_gate", stage="fallback-spill", exc=inner)

    head = data[:_GATE_FAILURE_HEAD_BYTES].decode("utf-8", "replace")
    lines = [
        f"[ctx gate-failed tool={tool_name or '?'} bytes={nbytes} "
        f"error={type(exc).__name__}]",
        "CTX_EMISSION_GATE: the output gate failed internally, so this result "
        "was NOT emitted raw (fail-closed): an unbounded tool result must "
        "never reach the context because gate code broke.",
    ]
    if handle:
        _GATE_STATS["handle"] = handle
        lines.append(f"Full output retained — retrieve on demand with:  {handle}")
    else:
        lines.append(
            "Full output could NOT be retained; only the excerpt below survives."
        )
    lines.append("")
    lines.append(f"head ({min(nbytes, _GATE_FAILURE_HEAD_BYTES)} of {nbytes} bytes):")
    lines.append(head)
    return "\n".join(lines)


# What the emission gate measured and did on this call, for the coverage
# ledger. A hand-off within one hook invocation (the gate is the only writer
# and runs once), the same idiom as _APPLY_ROOT.
_GATE_STATS: Any = _ThreadLocalDict()

#: Kinds whose result the gate never replaces (governance routes observe and
#: exempt; see ctx.governance.OBSERVE_REASONS / EXEMPT_REASONS).
_UNGATED_KINDS = frozenset({"edit", "skill", "control", "schema", "media"})

_RESPONSE_KEYS = ("tool_response", "toolResponse", "tool_output", "toolOutput",
                  "output", "result", "content")


def _tool_response(payload: dict[str, Any]) -> Any:
    for k in _RESPONSE_KEYS:
        if k in payload:
            return payload[k]
    return None


_MEDIA_TYPES = frozenset({"image", "pdf", "audio", "document"})
_MEDIA_SCAN_NODES = 4000  # bound on the walk below; a deeper result is not media-shaped
_DATA_URI_RE = re.compile(r"data:[\w.+-]+/[\w.+-]+;base64,", re.I)
_MEDIA_MIME_RE = re.compile(r"^(image|audio|video)/|^application/pdf$", re.I)
# Only for choosing where a digest may be WRITTEN (never for exempting a
# result from the gate): a long unbroken base64-alphabet run.
_ENCODED_RE = re.compile(r"[A-Za-z0-9+/=\r\n]{512,}")


def _looks_encoded(value: str) -> bool:
    return len(value) >= 512 and bool(_ENCODED_RE.fullmatch(value[:4096]))


def _media_reason(tr: Any) -> str | None:
    """Why this tool result is media the gate must not reshape, or None.

    Declared types first; content is never guessed at. The two shapes
    observed live on Claude Code declare themselves: a Bash result carries
    ``isImage`` and a Read result carries ``type``, so text is gated however
    it looks (hex dumps, sequences, base64 a model asked for) and only what
    the host marks as an image or document is left alone. A shape with no
    declared type is walked for declarations only: a content block typed
    image/audio/document, a MIME-keyed image output (a notebook's
    ``"image/png"``), ``isImage``, or a value that is wholly a base64 data:
    URI. When unsure, it is text. Bounded walk; pure.
    """
    if isinstance(tr, dict) and isinstance(tr.get("stdout"), str) and "interrupted" in tr:
        return "isImage" if tr.get("isImage") is True else None
    if isinstance(tr, dict) and isinstance(tr.get("type"), str) and isinstance(tr.get("file"), dict):
        kind = tr["type"].lower()
        if kind in _MEDIA_TYPES:
            return f"type={kind}"
        if kind == "text":
            return None
    stack = [(tr, 0)]
    seen = 0
    while stack and seen < _MEDIA_SCAN_NODES:
        node, depth = stack.pop()
        seen += 1
        if isinstance(node, str):
            if _DATA_URI_RE.match(node[:256]):
                return "data-uri"
        elif isinstance(node, dict):
            if node.get("isImage") is True:
                return "isImage"
            kind = node.get("type")
            if isinstance(kind, str) and kind.lower() in _MEDIA_TYPES:
                return f"type={kind.lower()}"
            for key, value in node.items():
                if isinstance(key, str) and _MEDIA_MIME_RE.match(key) and isinstance(value, str) and value:
                    return f"mime={key.lower()}"
            if depth < 12:
                stack.extend((v, depth + 1) for v in node.values()
                             if isinstance(v, (str, dict, list)))
        elif isinstance(node, list) and depth < 12:
            stack.extend((v, depth + 1) for v in node[:500])
    return None


def _jsize(value: Any) -> int:
    """Serialized size in UTF-8 bytes: the measure the budget is held to."""
    return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8", "replace"))


_PATHLIKE_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*://|/|~/|[A-Za-z]:[\\/]|\.{1,2}/)\S*$")
#: Structural-reduction ladder: (longest string kept, longest list kept).
_SHRINK_LADDER = ((1024, 20), (256, 8), (64, 3), (32, 1))


def _text_blocks(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(
        isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        for b in value)


def _digest_slot(value: Any) -> bool:
    """May the digest be written into this value? Text only: never a value
    that is path-like, URL-like or base64-like."""
    if isinstance(value, str):
        return not _PATHLIKE_RE.match(value[:4096]) and not _looks_encoded(value)
    return _text_blocks(value)


def _shrink(value: Any, keep: Any, max_str: int, max_list: int, pointer, log: list) -> Any:
    """``value`` with every over-long string and list reduced in place.

    Types never change: a string stays a string (a pointer to the stored
    result), a list stays a list of the same kind of element. ``keep`` is the
    one object (the digest) that is never reduced.
    """
    if value is keep:
        return value
    if isinstance(value, str):
        if len(value) > max_str:
            log.append(("str", len(value)))
            return pointer(len(value.encode("utf-8", "replace")))
        return value
    if isinstance(value, dict):
        return {k: _shrink(v, keep, max_str, max_list, pointer, log) for k, v in value.items()}
    if isinstance(value, list):
        items = [_shrink(v, keep, max_str, max_list, pointer, log) for v in value[:max_list]]
        if len(value) > max_list:
            log.append(("list", len(value)))
            if all(isinstance(v, str) for v in value):
                items.append(f"[ctx: {len(value) - max_list} more items elided]")
        return items
    return value


def _shape_output(tr: Any, text: str, budget: int,
                  handle: str | None = None) -> tuple[Any, str | None, bool]:
    """Fit a gate digest to a built-in tool's result, under a checked contract.

    Claude Code validates ``updatedToolOutput`` for built-in tools against the
    tool's output schema and silently ignores a value that does not match
    (confirmed live on 2.1.322: a string was dropped for Bash and Read, an
    object in the tool's own shape replaced what the model saw). The one
    obligation, checked rather than assumed: what is returned is in the
    result's own shape AND its serialized size plus any context text is
    within ``budget`` -- or ``shaped`` is False and nothing is replaced.

    * Shapes observed on a live host use an explicit field map: Bash's
      ``stdout`` (``stderr`` emptied, the digest covers both) and a text
      Read's ``file.content``.
    * Every other shape is reduced structurally, without guessing which field
      is "the content": over-long strings become a pointer to the stored
      result, over-long lists are cut (a list of strings gets a marker
      element), types never change, and the digest -- which states the true
      totals -- travels in ``additionalContext``. The digest goes into the
      result itself only when one text field is clearly dominant and is not
      path-, URL- or base64-like.
    * Each candidate is measured; over budget, the next stronger reduction is
      tried; when none fits, ``shaped`` is False.

    Returns ``(value, context, shaped)``. Media never reaches here.
    """
    # ``handle`` is the retrieval command the digest producer returned for
    # this result (``ctx get run:<id>#stdout``). It is passed in, never
    # recovered from ``text``: the digest quotes the raw tool output, so any
    # pattern search over it could pick up an address the tool itself wrote.

    def pointer(nbytes: int) -> str:
        where = handle or "the ctx digest"
        return f"[ctx: {nbytes} bytes elided; full result: {where}]"

    def fits(value: Any, context: str | None) -> bool:
        return _jsize(value) + (len(context.encode("utf-8", "replace")) if context else 0) <= budget

    if isinstance(tr, str):
        return (text, None, True) if fits(text, None) else (None, None, False)

    # Live-observed shapes: explicit field maps.
    mapped: Any = None
    if isinstance(tr, dict) and isinstance(tr.get("stdout"), str) and "interrupted" in tr:
        mapped = dict(tr, stdout=text)
        if isinstance(tr.get("stderr"), str):
            mapped["stderr"] = ""
    elif (isinstance(tr, dict) and tr.get("type") == "text" and isinstance(tr.get("file"), dict)
          and isinstance(tr["file"].get("content"), str)):
        mapped = dict(tr, file=dict(tr["file"], content=text))
    elif _text_blocks(tr):
        mapped = [{"type": "text", "text": text}]
    elif isinstance(tr, dict):
        # One clearly dominant text field (at least half the bytes) may carry
        # the digest; a path, URL or base64 value never does.
        total = _jsize(tr)
        for key, value in tr.items():
            if _digest_slot(value) and _jsize(value) * 2 >= total:
                mapped = dict(tr)
                mapped[key] = text if isinstance(value, str) else [{"type": "text", "text": text}]
                break
    if mapped is not None:
        if fits(mapped, None):
            return mapped, None, True
        keep = text if not isinstance(mapped, list) else None
        for max_str, max_list in _SHRINK_LADDER:
            log: list = []
            candidate = _shrink(mapped, keep, max_str, max_list, pointer, log)
            if fits(candidate, None):
                return candidate, None, True

    # Structural reduction, digest delivered alongside.
    for max_str, max_list in _SHRINK_LADDER:
        log = []
        candidate = _shrink(tr, None, max_str, max_list, pointer, log)
        lists = sorted({n for k, n in log if k == "list"}, reverse=True)[:5]
        strs = sum(1 for k, _ in log if k == "str")
        header = (
            "[ctx output-shaped] The tool result was shortened in place to fit the "
            f"output budget: {strs} long value(s) replaced by a pointer"
            + (f", {len([1 for k, _ in log if k == 'list'])} list(s) cut to {max_list} item(s) "
               f"(true lengths: {', '.join(str(n) for n in lists)})" if lists else "")
            + ". Counts beside them still describe the full result. Digest of the "
            "full result:\n")
        context = header + text
        if fits(candidate, context):
            return candidate, context, True
    return None, None, False


def _guard_window(payload: dict[str, Any], tr: Any, policy: dict[str, Any],
                  ws_root: str | None) -> dict[str, Any] | None:
    """The ``file`` object of a text Read the read guard itself bounded, else
    None.

    Decided the way :func:`classify_read` decided it, from the same facts and
    one ``stat``: a Claude Code ``Read`` of a file over ``max_inline_bytes``
    that is not ctx's own ledger, not a secret path and not outside the
    workspace, under a policy that lets the guard steer. Such a Read only
    runs at all because the guard rewrote it to a line window (otherwise it
    was denied or asked), so its result is a window the guard chose -- which
    the output gate must never turn into a digest of a different kind."""
    f = _read_text_file(tr)
    if f is None or str(payload.get("tool_name") or payload.get("toolName") or "") != "Read":
        return None
    n = f.get("numLines")
    max_lines = int(policy.get("max_inline_lines", _MAX_INLINE_LINES_DEFAULT))
    if not isinstance(n, int) or isinstance(n, bool) or not 0 < n <= max_lines:
        return None
    if not _steering_allows(policy):
        return None
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    path = f.get("filePath") or (ti.get("file_path") if isinstance(ti, dict) else None)
    if not isinstance(path, str) or not path:
        return None
    if ws_root and not os.path.isabs(path):
        path = os.path.join(ws_root, path)
    if _LEDGER_DIR_NAME in path.replace("\\", "/").split("/"):
        return None
    if _is_secret_path(path, ws_root) or _path_outside(path, ws_root):
        return None
    try:
        size = os.stat(path).st_size
    except OSError:
        return None
    if size <= int(policy.get("max_inline_bytes", _MAX_INLINE_BYTES_DEFAULT)):
        return None
    return f


def _fit_read_window(tr: dict[str, Any], f: dict[str, Any], budget: int,
                     policy: dict[str, Any]) -> tuple[Any, str, int] | None:
    """The largest leading part of a guard-bounded Read window that fits
    ``budget`` (serialized result plus note, the measure every shaped output
    is held to), as the same Read result a smaller ``limit`` would have
    produced -- whole lines, ``numLines`` set to match -- plus one note naming
    the lines shown and the ``offset`` to continue from.

    Returns ``(value, note, delivered_bytes)``, or None when not even the
    first line fits (one enormous line), where the caller falls back to the
    ordinary digest.

    What the hook sends is redacted first, then cut: every secret in the
    window is replaced by its marker one line segment at a time
    (``mask_hits``), so a multi-line key keeps its line count and
    ``numLines``, the note's range and the continuation offset still name
    exactly the source lines shown. The budget is measured on the redacted
    text; the cut itself goes through ``clip_redacting``. Limit: a key whose
    BEGIN line lies above the window is not seen (a native Read of that
    window would show the same lines)."""
    from ctx.textutil import clip_redacting, mask_hits, secret_hits

    red = _redaction_policy(policy)
    content = f["content"]
    hits = secret_hits(content, 0, len(content), policy=red)
    if hits:
        content = mask_hits(content, 0, len(content), hits)
    start = f.get("startLine")
    start = start if isinstance(start, int) and not isinstance(start, bool) and start > 0 else 1
    ends: list[int] = []
    pos = 0
    while True:
        i = content.find("\n", pos)
        if i < 0:
            ends.append(len(content))
            break
        ends.append(i)
        pos = i + 1
    total = f.get("totalLines")
    of_total = (f" of {total:,}" if isinstance(total, int)
                and not isinstance(total, bool) and total > 0 else "")

    def build(k: int) -> tuple[Any, str, str]:
        text = clip_redacting(content, ends[k - 1], red)
        note = (f"CTX_CONTEXT_GUARD: this Read was cut to fit the {budget:,}-byte output "
                f"budget; it shows lines {start}-{start + k - 1}{of_total}. "
                f"Continue with Read offset={start + k} limit={k}.")
        return dict(tr, file=dict(f, content=text, numLines=k)), note, text

    def fits(k: int) -> bool:
        value, note, _ = build(k)
        return _jsize(value) + len(note.encode("utf-8", "replace")) <= budget

    lo, hi = 0, len(ends) - 1  # all lines did not fit: that is why we are here
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(mid):
            lo = mid
        else:
            hi = mid - 1
    if lo < 1:
        return None
    value, note, text = build(lo)
    return value, note, len(text.encode("utf-8", "replace"))


def _settle_window_charge(payload: dict[str, Any], ws_root: str | None,
                          policy: dict[str, Any], delivered: int) -> None:
    """Settle the session read ledger for a guard-bounded Read: PreToolUse
    charged ``max_inline_bytes`` up front (it cannot know the window's size
    without reading the file); what the model received is ``delivered``.
    Fail-open, like every ledger write."""
    try:
        session_id = str(payload.get("session_id") or payload.get("conversation_id")
                         or payload.get("conversationId") or "unknown")
        charged = int(policy.get("max_inline_bytes", _MAX_INLINE_BYTES_DEFAULT))
        delta = delivered - charged
        if delta < 0:
            # Never below zero: a refund is only of what was charged.
            delta = max(delta, -_ledger_charge(ws_root, session_id, 0))
        if delta:
            _ledger_charge(ws_root, session_id, delta)
    except Exception:
        pass


def _shape_replacement(tr: Any, text: str, budget: int = _MAX_TOOL_OUTPUT_BYTES_DEFAULT,
                       handle: str | None = None) -> tuple[Any, bool]:
    """Back-compatible view of :func:`_shape_output`: ``(value, shaped)``."""
    value, _context, shaped = _shape_output(tr, text, budget, handle)
    return (value, True) if shaped else (text, False)


_COVERAGE_LEDGER = "coverage.jsonl"
_COVERAGE_LEDGER_OLD = "coverage.1.jsonl"
COVERAGE_MAX_BYTES = 512 * 1024  # per generation; two generations are kept
COVERAGE_SCHEMA = "ctx.coverage/v1"
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.:/@-]")


def _safe_id(value: Any, limit: int = 64) -> str:
    return _SAFE_ID_RE.sub("_", str(value or ""))[:limit]


def _rotate_coverage(ledger_dir: str, path: str) -> None:
    """Rotate ``path`` into the kept generation, once, under concurrency.

    Several hook processes append at once, and each sees the same over-cap
    size. Unserialized, the second one renamed the *fresh* file the first
    had just started over the generation the first had just kept -- losing
    it. So the decision is re-made under an exclusive lock: only a process
    that still sees the file over the cap rotates. Taken only on this rare
    path; ``fcntl`` is imported here, never at module scope (hot path).
    Without ``fcntl`` (Windows) it degrades to the unlocked rotation.
    """
    try:
        import fcntl
    except ImportError:
        os.replace(path, os.path.join(ledger_dir, _COVERAGE_LEDGER_OLD))
        return
    with open(os.path.join(ledger_dir, _COVERAGE_LEDGER + ".lock"), "a") as lock:
        try:
            # Never wait: telemetry must not delay a decision. If another
            # hook holds the lock (or is stopped holding it), it is rotating;
            # this call just appends to whichever file is current.
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        try:
            if os.stat(path).st_size > COVERAGE_MAX_BYTES:
                os.replace(path, os.path.join(ledger_dir, _COVERAGE_LEDGER_OLD))
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _note_coverage(
    ws_root: str | None,
    flavor: str,
    stage: str,
    payload: dict[str, Any],
    kind: str,
    route: str,
    decision: str,
    raw: int | None = None,
    emitted: int | None = None,
    note: str | None = None,
) -> None:
    """One line per hooked tool call to ``.ctx-session-reads/coverage.jsonl``.

    Identity only, never arguments or content: the tool name; for an MCP tool
    the server and tool; for a skill the skill's name. Plus the stage, the
    declared route, what this call's decision was, and raw versus emitted
    bytes where the hook knows them. Fail-open: telemetry never changes a
    decision and never raises.
    """
    if not ws_root:
        return
    try:
        import time

        name = str(payload.get("tool_name") or payload.get("toolName") or "")
        row: dict[str, Any] = {
            "schema": COVERAGE_SCHEMA,
            "ts": int(time.time()),
            "host": flavor,
            "stage": stage,
            "tool": _safe_id(name),
            "kind": kind,
            "route": route,
            "decision": decision,
        }
        session = payload.get("session_id") or payload.get("conversationId") \
            or payload.get("conversation_id") or payload.get("sessionId")
        if session:
            row["session"] = _safe_id(session, 64)
        if kind == "mcp":
            server, tool = _gov.mcp_identity(name, payload)
            row["mcp_server"], row["mcp_tool"] = _safe_id(server), _safe_id(tool)
        elif kind == "skill":
            ti = payload.get("tool_input") or payload.get("toolInput") or {}
            if isinstance(ti, dict):
                for key in ("skill", "name", "skill_name", "command"):
                    if isinstance(ti.get(key), str) and ti[key].strip():
                        row["skill"] = _safe_id(ti[key].strip().split()[0])
                        break
        if isinstance(raw, int):
            row["raw_bytes"] = raw
        if isinstance(emitted, int):
            row["emitted_bytes"] = emitted
        if note:
            row["note"] = _safe_id(note)
        ledger_dir = session_reads_dir(ws_root)
        os.makedirs(ledger_dir, exist_ok=True)
        # The ledger directory ignores itself, so git (status, ls-files,
        # clean) and ripgrep never report ctx's bookkeeping as the user's
        # files, even in a repository whose own ignore file does not name it.
        # Nothing under it holds command text (sessiondir.PRIVATE_LEDGERS),
        # so a content search that does walk it finds none of its own
        # patterns; a listing that walks it shows it, as it shows .git.
        self_ignore = os.path.join(ledger_dir, ".gitignore")
        if not os.path.exists(self_ignore):
            with open(self_ignore, "w", encoding="utf-8") as fh:
                fh.write("*\n")
        path = os.path.join(ledger_dir, _COVERAGE_LEDGER)
        # Bounded: past COVERAGE_MAX_BYTES the file becomes the single kept
        # generation (coverage.1.jsonl, replacing the previous one) and a
        # fresh file starts. One stat per call; the report never reads more
        # than two generations, whatever the total history.
        try:
            if os.stat(path).st_size > COVERAGE_MAX_BYTES:
                _rotate_coverage(ledger_dir, path)
        except OSError:
            pass
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    except Exception:
        pass


def _pre_decision_label(decision: dict[str, Any] | None, flavor: str,
                        payload: dict[str, Any] | None = None) -> str:
    """What the input side did to this call, in one word."""
    d = decision or {}
    if isinstance(d.get("rewrite"), dict):
        if flavor == "antigravity":
            # What the emitter actually sent (_to_antigravity_schema notes it).
            if d.get("_agy_sent") == "unsteered":
                # A dropped wait steer: the call went out as classified.
                return _pre_decision_label(_unsteered(d), flavor, payload)
            return {"allow": "rewritten", "force_ask": "rewritten_asked"}.get(
                str(d.get("_agy_sent", "")), "denied")
        name = str((payload or {}).get("tool_name") or (payload or {}).get("toolName") or "")
        return "rewritten" if can_rewrite_call(flavor, name or None, payload) else "denied"
    if d.get("_ask_capture") and d.get("_agy_sent") in ("force_ask", "deny"):
        return "rewritten_asked" if d["_agy_sent"] == "force_ask" else "denied"
    return {"deny": "denied", "force_ask": "asked", "ask": "asked"}.get(
        str(d.get("decision", "allow")), "allowed")


def _note_pre_coverage(
    payload: dict[str, Any],
    flavor: str,
    ws_root: str | None,
    policy: dict[str, Any] | None,
    decision: dict[str, Any] | None,
) -> None:
    if not ws_root:
        return
    try:
        name = str(payload.get("tool_name") or payload.get("toolName") or "")
        kind = _governed_kind(name, flavor, payload)
        pol = policy or {}
        pre, _post = _gov.stage_routes(
            kind, DIALECT_CAPS.get(flavor, {}),
            collapse=bool(pol.get("collapse", True)),
            steering=_steering_allows(pol) if pol else True,
            host=flavor, name=name,
            shell_rewrite=str((pol or {}).get("steering", "auto")) == "rewrite",
        )
        if pre in ("rewrite", "bound") and flavor == "antigravity" and _agy_legacy(payload):
            pre = "deny_steer"
        label = ("advisory" if pol.get("mode") == "advisory"
                 else _pre_decision_label(decision, flavor, payload))
        note = pol.get("_media_note")
        if note and kind == "media":
            # Codex view_image: the table's route is "exempt", but a media
            # decision was made on its input side; record the route it took.
            pre = "media"
        _note_coverage(ws_root, flavor, "pre", payload, kind, pre or "observe", label,
                       note=str(note) if note else None)
    except Exception:
        pass


def _ran_ctx(payload: dict[str, Any]) -> bool:
    """Was this tool call exactly one ctx command? Judged from the call's
    own input (what was run), never from its output; see
    :func:`_is_ctx_invocation`."""
    cwd = None
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    if isinstance(ti, dict):
        cwd = ti.get("cwd") or ti.get("Cwd")
    return _is_ctx_invocation(_tool_command(payload), cwd or payload.get("cwd"))


#: Largest host-saved output the gate takes in from the host's own file.
_HOST_FULL_MAX = 256 * 1024 * 1024


def _host_full_output(payload: dict[str, Any], tr: dict[str, Any]) -> str | None:
    """The full output Claude Code saved for a large Bash result, or None.

    Observed on 2.1.322: for a 300 KB and a 5 MB output PostToolUse receives
    ``stdout`` = the LAST 30,000 characters (``stdoutHoldsOutputEnd``) plus
    ``persistedOutputPath`` / ``persistedOutputSize``, a file under
    ``<config>/projects/<project>/<session_id>/tool-results/``. Only that
    location is trusted -- never a path the output merely mentions: the file
    must resolve inside the host's projects directory, in a ``tool-results``
    directory of THIS session, be a regular file (not a link) and have
    exactly the size the host reported."""
    path = tr.get("persistedOutputPath")
    size = tr.get("persistedOutputSize")
    session = str(payload.get("session_id") or "")
    if not isinstance(path, str) or not isinstance(size, int) or not session:
        return None
    if size <= 0 or size > _HOST_FULL_MAX or "/" in session or session in (".", ".."):
        return None
    config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    projects = os.path.realpath(os.path.join(config, "projects"))
    real = os.path.realpath(path)
    if real != os.path.abspath(path) or not real.startswith(projects + os.sep):
        return None
    parts = os.path.relpath(real, projects).split(os.sep)
    if len(parts) != 4 or parts[1] != session or parts[2] != "tool-results":
        return None
    st = os.lstat(real)
    import stat as _stat

    if not _stat.S_ISREG(st.st_mode) or st.st_size != size:
        return None
    with open(real, "rb") as fh:
        data = fh.read(size + 1)
    if len(data) != size:
        return None
    return data.decode("utf-8", "replace")


def _has_nonempty_tool_result(payload: dict[str, Any]) -> bool:
    """True when a PostToolUse payload actually carries a non-empty result."""
    for key in _RESPONSE_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val:
            return True
        if isinstance(val, (dict, list)) and val:
            return True
    return False


def _effective_output_substitution(
    flavor: str, payload: dict[str, Any] | None = None
) -> bool:
    """Whether this invocation can substitute PostToolUse tool output.

    Respects the static dialect table first, plus the opt-in
    ``CTX_ANTIGRAVITY_OVERWRITE_RESULT`` toggle for Antigravity hosts whose
    PostToolUse contract delivers the tool result and accepts
    ``{"overwriteResult": ...}``.
    """
    if can_substitute_output(flavor):
        return True
    if flavor == "antigravity" and _env_flag("CTX_ANTIGRAVITY_OVERWRITE_RESULT"):
        return payload is None or _has_nonempty_tool_result(payload)
    return False


def _read_target_basename(payload: dict[str, Any]) -> str:
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    if not isinstance(ti, dict):
        return ""
    for key in ("AbsolutePath", "TargetFile", "file_path", "filePath", "path", "Path"):
        val = ti.get(key)
        if isinstance(val, str) and val:
            return os.path.basename(val)
    return ""


def _verdict_digest_covers_all(
    ws_root: str | None,
    tool_name: str,
    stdout: str,
    stderr: str,
    command: str,
    raw_size: int,
) -> bool:
    """Store-free check that a structured verdict profile covers 100% of output."""
    try:
        from ctx.digest import detect_profile
        from ctx.digest.base import DigestContext, StreamView
        from ctx.workspace import resolve_workspace

        ws = resolve_workspace(ws_root or ".")
        out_b = stdout.encode("utf-8", "replace")
        err_b = stderr.encode("utf-8", "replace")
        out_lines = len(stdout.split("\n")) - (1 if stdout.endswith("\n") else 0) if stdout else 0
        err_lines = len(stderr.split("\n")) - (1 if stderr.endswith("\n") else 0) if stderr else 0
        out_view = StreamView("stdout", len(out_b), out_lines, "text/plain", stdout, True)
        err_view = StreamView("stderr", len(err_b), err_lines, "text/plain", stderr, True)
        manifest = {
            "argv": _command_argv(command) or [tool_name],
            "cwd": ".",
            "shell": False,
            "result": {"exitCode": 0, "signal": None, "timedOut": False},
            "streams": {
                "stdout": {"blob": "sha256:" + ("0" * 64), "bytes": out_view.bytes, "lines": out_view.lines},
                "stderr": {"blob": "sha256:" + ("0" * 64), "bytes": err_view.bytes, "lines": err_view.lines},
            },
        }
        dctx = DigestContext(ws=ws, manifest=manifest, stdout=out_view, stderr=err_view, store=None)
        profile, _ = detect_profile(dctx)
        body = profile.render(dctx)
        rendered = f"[ctx run:PENDING profile={profile.version}]\n{body}"
        return (
            gate_policy.verdict_coverage_complete(rendered)
            and len(rendered.encode("utf-8")) + 128 < raw_size
        )
    except Exception:  # fail-open: opt-in verdict coverage falls back to base threshold
        return False


def _emission_gate(payload: dict[str, Any], flavor: str, reserve: int = 0) -> str | None:
    """The universal output-side gate. When a tool result exceeds the byte
    budget, persist it losslessly and return a bounded digest (with a working
    ``ctx get`` ref) to substitute for the raw output via ``updatedToolOutput``.
    Returns None to pass the result through untouched.

    Fail-CLOSED (this used to be fail-open, which meant a bug in gate code
    silently released unbounded raw output with no telemetry): once the result
    is known to be over budget, no internal error may return None. Failures
    below that point degrade to a bounded digest carrying a retrieval handle —
    "bounded + retrievable", never "everything" and never "nothing".

    Returning None stays legal only for the cases that are genuinely *not*
    gate failures: a flavor with no substitution field, no tool result present,
    a ctx-authored result (recursion guard), advisory mode, and under-budget
    output. A broken *policy* read does not open the gate — the built-in
    default budget is used instead.

    Claude Code (``updatedToolOutput``) and Codex (``decision:block`` + reason,
    https://learn.chatgpt.com/docs/hooks) both have a substitution field.
    Antigravity's published PostToolUse contract has none — its only legal
    output is ``{}`` (https://antigravity.google/docs/hooks) — so there the gate
    **still persists** the over-budget result and then returns None. The raw
    bytes reach the transcript on that host (nothing can stop them), but they
    also reach the store, so the result keeps an address and ``ctx get`` can
    resolve it afterwards. Capture is worth having even where substitution is
    impossible; the alternative is bytes that flood *and* vanish.

    A Read window the read guard itself bounded (:func:`_guard_window`) is
    never digested on Claude Code: over budget it is cut to its largest
    leading part that fits (``reserve`` bytes are kept for the context text
    that travels with it), returned as the note, and the fitted result is
    left in ``_GATE_STATS["window"]`` for the caller to send.
    """
    can_substitute = _effective_output_substitution(flavor, payload)
    _GATE_STATS.clear()

    # -- phase 1: is there anything to gate at all? Pure and cheap; a failure
    # here means we never saw a tool result, so there is nothing to bound.
    try:
        tool_name = str(payload.get("tool_name") or payload.get("toolName") or "")
        tr = None
        for k in ("tool_response", "toolResponse", "tool_output", "toolOutput", "output", "result", "content"):
            if k in payload:
                tr = payload[k]
                break
        if tr is None:
            return None
    except Exception:
        return None

    # Resolved early (pure, cheap) so every failure below has a ledger to
    # report into instead of vanishing.
    ws_root: str | None = None
    try:
        ws_root = _resolve_workspace_root(payload)
    except Exception as exc:
        _note_guard_failure(None, op="emission_gate", stage="workspace", exc=exc)

    try:
        stdout, stderr = _normalize_tool_response(tr)
    except Exception as exc:
        # We hold bytes we cannot interpret — coerce rather than pass through.
        _note_guard_failure(ws_root, op="emission_gate", stage="normalize", exc=exc)
        stdout, stderr = _coerce_text(tr), ""
    host_note = ""
    if flavor == "claude-code" and isinstance(tr, dict):
        try:
            full = _host_full_output(payload, tr)
            if full is not None:
                stdout = full
            elif isinstance(tr.get("persistedOutputSize"), int) and \
                    tr["persistedOutputSize"] > len(stdout.encode("utf-8", "replace")):
                host_note = (
                    f"\n[ctx: stored copy is what Claude Code handed the hook: the last "
                    f"{len(stdout)} characters of {tr['persistedOutputSize']} bytes. For a "
                    f"full capture run: ctx run -- {_tool_command(payload) or '<command>'}]")
        except Exception:
            pass

    # Never digest our own digests or ctx's own tool results (recursion /
    # double-wrap guard). "[ctx " covers every ctx header — run: (digest),
    # get / search / stats (retrieval) — so a large `ctx get` slice run via
    # Bash is not itself re-digested. "densified:" is the reflex arc's
    # declared-densification header prepended above the "[ctx run:" line.
    # The header alone is not trusted: tool output can begin with "[ctx " too,
    # and a flood that does would pass ungated. It counts only when ctx is
    # what ran (a ctx MCP tool, or a shell command whose program is ctx).
    if _is_ctx_mcp_call(payload) or (
        stdout.lstrip().startswith(("[ctx ", "densified:")) and _ran_ctx(payload)
    ):
        _GATE_STATS["decision"] = "ctx_output"
        return None

    passthrough = _passthrough_filenames()
    if (
        passthrough
        and _tool_kind(tool_name, flavor, payload) == "read"
        and _read_target_basename(payload) in passthrough
    ):
        _GATE_STATS["decision"] = "passthrough"
        return None

    # -- phase 2: budget. A broken policy read degrades to the built-in
    # default threshold; it must not skip the gate.
    threshold = _MAX_TOOL_OUTPUT_BYTES_DEFAULT
    window: dict[str, Any] | None = None
    policy: dict[str, Any] = {}
    try:
        policy = _apply_window_pressure(_load_guard_policy(ws_root), ws_root)
        if str(policy.get("mode")) == "advisory":
            _GATE_STATS["decision"] = "advisory"
            return None
        threshold = int(
            policy.get("max_tool_output_bytes", _MAX_TOOL_OUTPUT_BYTES_DEFAULT)
        )
        if flavor == "claude-code":
            window = _guard_window(payload, tr, policy, ws_root)
    except Exception as exc:
        window = None
        _note_guard_failure(ws_root, op="emission_gate", stage="policy", exc=exc)

    try:
        size = len(stdout.encode("utf-8")) + len(stderr.encode("utf-8"))
    except Exception:
        size = threshold + 1  # cannot measure → treat as over budget
    command = _tool_command(payload)
    is_error = bool(
        payload.get("is_error")
        or payload.get("isError")
        or (isinstance(tr, dict) and tr.get("is_error"))
        or (isinstance(tr, dict) and tr.get("isError"))
    )

    gate_intent = "standard"
    gate_direction = "default"
    gate_budget_pct: float | None = None
    coverage_complete: bool | None = None
    try:
        raw_cap = int(policy.get("_raw_max_tool_output_bytes", threshold))
        explicit_cap = bool(policy.get("_explicit_max_tool_output_bytes", False))
        verdict_opt_in = bool(policy.get("verdict_coverage_gate", False))
        dense = False
        if command and (size > raw_cap or verdict_opt_in):
            try:
                from ctx import reflex

                sig = reflex.command_signature(command)
                if sig:
                    dense = reflex.densify_latched(ws_root, sig)
            except Exception:  # fail-open: reflex densify lookup must not block emission gate
                dense = False
        gate_dec = gate_policy.resolve_gate(
            ws_root,
            base_bytes=raw_cap,
            explicit_cap=explicit_cap,
            window_pressure_pct=float(
                policy.get("window_pressure_pct", _WINDOW_PRESSURE_PCT_DEFAULT)
            ),
            cmd_str=command or "",
            tool_name=tool_name,
            is_error=is_error,
            dense=dense,
            verdict_coverage_gate=verdict_opt_in,
            default_bytes=_MAX_TOOL_OUTPUT_BYTES_DEFAULT,
        )
        threshold = gate_dec.threshold_bytes
        gate_intent = gate_dec.intent
        gate_direction = gate_dec.direction
        gate_budget_pct = gate_dec.budget_pct
        if (
            gate_dec.verdict_candidate_bytes > 0
            and gate_dec.verdict_candidate_bytes < size <= threshold
            and window is None
            and can_substitute
            and not is_error
            and _verdict_digest_covers_all(
                ws_root, tool_name, stdout, stderr, command, size
            )
        ):
            threshold = gate_dec.verdict_candidate_bytes
            gate_direction = "verdict_lowered"
            coverage_complete = True
    except Exception:  # fail-open: unified gate policy falls back to configured threshold
        pass

    _GATE_STATS["raw"] = size
    _GATE_STATS["threshold"] = threshold
    _GATE_STATS["decision"] = "pass"
    _GATE_STATS["intent"] = gate_intent
    _GATE_STATS["direction"] = gate_direction
    try:
        read_delta_text, _read_recorded = _try_read_delta(
            payload,
            flavor,
            tr,
            stdout,
            ws_root,
            policy,
            can_substitute,
            threshold,
            reserve,
            is_error=is_error,
            over_budget=size > threshold,
            window=window,
        )
        if read_delta_text is not None:
            return read_delta_text
    except Exception:
        pass
    if size <= threshold:
        if window is not None:
            _settle_window_charge(payload, ws_root, policy, size)
        if can_substitute and _single_named_pytest(command or ""):
            try:
                from ctx import reflex

                reflex.note_steer_result(
                    ws_root,
                    command or "",
                    raw_bytes=size,
                    gated=False,
                    is_error=is_error,
                )
            except Exception:
                pass
        gate_policy.record_gate_event(
            ws_root,
            tool=tool_name,
            intent=gate_intent,
            raw_bytes=size,
            threshold_bytes=threshold,
            digest_bytes=None,
            is_error=is_error,
            budget_pct=gate_budget_pct,
            direction=gate_direction,
            coverage_complete=coverage_complete,
            decision="pass",
        )
        return None  # under budget → byte-identical pass-through

    # -- phase 3: over budget. From here None would mean "emit everything
    # raw", so every failure degrades to the bounded fallback instead.
    if window is not None and isinstance(tr, dict):
        try:
            fitted = _fit_read_window(tr, window, threshold - max(0, reserve), policy)
        except Exception as exc:
            fitted = None
            _note_guard_failure(ws_root, op="emission_gate", stage="window", exc=exc)
        if fitted is not None:
            value, note, delivered = fitted
            _settle_window_charge(payload, ws_root, policy, delivered)
            try:
                _record_fitted_read(payload, ws_root, policy, value)
            except Exception:
                pass
            _GATE_STATS["window"] = (value, note)
            _GATE_STATS["decision"] = "window_fitted"
            gate_policy.record_gate_event(
                ws_root,
                tool=tool_name,
                intent=gate_intent,
                raw_bytes=size,
                threshold_bytes=threshold,
                digest_bytes=delivered,
                is_error=is_error,
                budget_pct=gate_budget_pct,
                direction=gate_direction,
                coverage_complete=coverage_complete,
                decision="window_fitted",
            )
            return note
        # Not even one whole line fits (one enormous line): the ordinary
        # digest below, of the file's text, with its handle.
    try:
        # Lazy: only pay the Store/digest import cost on the over-budget path.
        from ctx import task_context
        from ctx.digest import digest_output
        from ctx.store import Store
        from ctx.workspace import resolve_workspace

        ws = resolve_workspace(ws_root or ".")
        store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
        tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
        if not isinstance(tool_input, dict):
            tool_input = {}
        micro_intent = ""
        focus_ctx: str | None = None
        try:
            micro_intent = task_context.extract_tool_intent(
                tool_name, tool_input, command=command or ""
            )
            focus_ctx = task_context.current_focus_context(
                str(ws.root), tool_intent=micro_intent
            )
            if gate_intent == "read":
                tfiles = tuple(
                    str(tool_input.get(k))
                    for k in ("file_path", "filePath", "path", "TargetFile", "AbsolutePath")
                    if isinstance(tool_input.get(k), str) and tool_input.get(k)
                )
                if tfiles or micro_intent:
                    task_context.note_working_set(
                        str(ws.root), files=tfiles, intent=micro_intent
                    )
        except Exception:  # fail-open: live micro-intent focus extraction must not block digest
            focus_ctx = None
        _GATE_STATS.pop("handle", None)
        text, _short = digest_output(
            store,
            ws,
            tool_name,
            stdout,
            stderr,
            is_error=is_error,
            argv=_command_argv(command),
            contained=can_substitute,
            # Name this harness so the relay fan-out can skip it: an agent
            # watching `digest` wants a peer's expensive output, not an echo
            # of the flood it just produced itself.
            producer=_relay_subscriber(flavor, payload),
            # A live delivery: [picker] mode shadow/model may consult the
            # decision endpoint here (never by default).
            picker=True,
            focus=focus_ctx,
        )
        if not isinstance(text, str) or not text.strip():
            raise ValueError("digest produced no text")
        if isinstance(_short, str) and re.fullmatch(r"[0-9a-f]{6,64}", _short):
            _GATE_STATS["handle"] = f"ctx get run:{_short}#stdout"
        # A speculative-native result that crossed the gate is now a proven
        # flood for this signature. Feed that wire truth back into the reflex
        # state so the next same-signature call is captured at birth.
        if command and _single_named_pytest(command):
            try:
                from ctx import reflex

                reflex.note_intervention(
                    ws.root, reflex.command_signature(command), _short
                )
                reflex.note_steer_result(
                    ws.root,
                    command,
                    raw_bytes=size,
                    gated=True,
                    is_error=is_error,
                )
            except Exception:
                pass
        # digest_output has now persisted the raw bytes. A host that cannot
        # substitute gets None — the transcript keeps the raw result, but the
        # artifact exists and is addressable.
        if can_substitute and flavor == "codex":
            outcome = "reported_error" if is_error else "not_reported"
            text = (
                "[ctx output-contained] capture=stored; tool_error=" + outcome + "\n"
                "The tool returned output. Codex uses a post-tool block to display "
                "this digest; that block is not evidence of a tool failure. "
                "Retrieve the captured result below before retrying. If a batch "
                "stopped here, check which later calls ran before resuming.\n" + text
            )
        if host_note:
            text = text.rstrip("\n") + host_note
        _GATE_STATS["decision"] = "replaced" if can_substitute else "captured"
        gate_policy.record_gate_event(
            ws_root,
            tool=tool_name,
            intent=gate_intent,
            raw_bytes=size,
            threshold_bytes=threshold,
            digest_bytes=len(text.encode("utf-8")),
            is_error=is_error,
            budget_pct=gate_budget_pct,
            direction=gate_direction,
            coverage_complete=coverage_complete,
            decision=_GATE_STATS["decision"],
            ref=f"run:{_short}" if isinstance(_short, str) and _short else None,
        )
        return text if can_substitute else None
    except Exception as exc:
        _note_guard_failure(ws_root, op="emission_gate", stage="digest", exc=exc)
        _GATE_STATS["decision"] = "gate_failed"
        if not can_substitute:
            # Nothing to fail closed *to*: this host has no substitution field,
            # so the raw result was always going to reach the transcript. The
            # failure is recorded above rather than dressed up as containment.
            return None
        try:
            return _gate_failure_digest(ws_root, tool_name, stdout, stderr, exc)
        except Exception:
            # The net itself tore. Still bounded, still explicit.
            return (
                "[ctx gate-failed]\nCTX_EMISSION_GATE: the output gate failed and "
                "the result could not be bounded safely, so it was withheld."
            )


def _agy_event(payload: dict[str, Any]) -> str:
    """``SessionStart`` / ``PreInvocation`` from an agy 1.5.4+ payload, else ""."""
    ev = payload.get("hookEventName") if isinstance(payload, dict) else None
    return ev if isinstance(ev, str) else ""


def _read_stdin_safe() -> str:
    try:
        return sys.stdin.read()
    except OSError:
        return ""


def _inject_cwd(payload: dict[str, Any], cwd: str | None) -> None:
    if cwd and not payload.get("cwd") and not payload.get("Cwd"):
        payload["cwd"] = cwd


def _run_session_start(
    flavor: str = "antigravity", raw: str = "", *, cwd: str | None = None
) -> str:
    advisory = ""
    payload: dict[str, Any] = {}
    try:
        payload = _normalize_payload(json.loads(raw) if raw.strip() else {})
        _inject_cwd(payload, cwd)
    except Exception:
        payload = {}
    event = _agy_event(payload) if flavor == "antigravity" else ""
    stage = "pre-invocation" if event == "PreInvocation" else "session-start"
    try:
        ws = _resolve_workspace_root(payload) if event != "PreInvocation" else None
        if ws:
            from ctx.config import load_config
            from ctx.surface import preflight

            from pathlib import Path

            sp = load_config(Path(ws)).surface
            if sp.gate != "off":
                advisory = preflight(
                    ws, max_static_tokens=sp.max_static_tokens,
                    default_profile=sp.default_profile, gateway=sp.gateway,
                    probe=sp.probe, host=_RELAY_HOST.get(flavor, flavor))
    except Exception:
        advisory = ""
    if stage == "session-start" and ws:
        try:
            pol = _load_guard_policy(ws)
            if _exploration_lsp_enabled(pol):
                from ctx import explore_lsp

                explore_lsp.warm_workspace(ws)
        except (OSError, ValueError, RuntimeError):
            pass
    try:
        # A fresh session drains everything, interrupts included: there is no
        # turn in flight to stop, so the backlog is simply what this harness
        # missed while it was not running. On Antigravity, PreInvocation fires
        # before every model call, which makes it that host's relay delivery
        # point mid-session: its PostToolUse contract has exactly one legal
        # output and cannot carry advisory text.
        relay_text, _ = _relay_drain(payload if isinstance(payload, dict) else {},
                                     flavor, stage)
        if relay_text:
            advisory = f"{advisory}\n{relay_text}" if advisory else relay_text
    except Exception:
        pass
    if flavor == "antigravity" and event == "PreInvocation":
        try:
            agy_ws = _resolve_workspace_root(payload)
            if agy_ws and os.path.isfile(session_reads_dir(agy_ws, "explore-lsp.json")):
                from ctx import explore_lsp

                ephemeral_lsp = explore_lsp.drain_ephemeral(agy_ws, _hook_session_id(payload))
                if ephemeral_lsp:
                    advisory = f"{advisory}\n{ephemeral_lsp}" if advisory else ephemeral_lsp
        except Exception:  # fail-open: Antigravity exploration LSP drain is advisory
            pass
    carried = 0
    if flavor == "claude-code" and payload.get("source") == "clear" and ws:
        try:
            from ctx import carry

            # The host cuts context at 10,000 characters, the advisory included.
            said, carried = carry.arrive(payload, ws, carry.MAX_CHARS - len(advisory))
            if said:
                advisory = f"{advisory}\n{said}" if advisory else said
        except (OSError, ValueError, TypeError) as exc:
            _note_guard_failure(ws, op="session_start", stage="carry", exc=exc)
    if flavor in ("claude-code", "codex"):
        emitted: dict[str, Any] = (
            {"hookSpecificOutput": {"hookEventName": "SessionStart",
                                    "additionalContext": advisory}}
            if advisory else {"continue": True}
        )
        if carried:
            emitted["systemMessage"] = (
                f"ctx: kept what was said before /clear ({carried} request{'s' if carried != 1 else ''}, "
                f"about {len(said) // 4:,} tokens). /clear again to start empty.")
    elif event == "SessionStart":
        # Persistent, once: {"systemMessage": {"systemMessage": text}} is the
        # documented SessionStart step shape, verified live on agy 1.5.5.
        emitted = (
            {"injectSteps": [{"systemMessage": {"systemMessage": advisory}}]}
            if advisory else {}
        )
    else:
        # PreInvocation: ephemeral by default, so per-call text does not
        # accumulate in the transcript (https://antigravity.google/docs/hooks).
        # Hosts that prefer hidden systemMessage steps opt in via
        # CTX_PRE_INVOCATION_STEP_FORMAT=system_message.
        step_fmt = os.environ.get("CTX_PRE_INVOCATION_STEP_FORMAT", "").strip().lower()
        if not advisory:
            emitted = {}
        elif step_fmt == "system_message":
            emitted = {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": advisory,
                            "renderInfo": {"hidden": True},
                        }
                    }
                ]
            }
        else:
            emitted = {"injectSteps": [{"ephemeralMessage": advisory}]}
    return json.dumps(emitted, sort_keys=True) + "\n"


def _claude_env(raw: str, env_file: str) -> None:
    """``[tests] quick`` on Claude Code: its commands run as typed (R2 of
    :func:`_claude_permission_gate`), so what ``ctx run`` would add to their
    environment goes into the file the host reads before each command."""
    payload = _normalize_payload(json.loads(raw) if raw.strip() else {})
    root = _resolve_workspace_root(payload)
    if not root:
        return
    from pathlib import Path

    from ctx.config import load_config

    if not load_config(Path(root)).tests.quick:
        return
    from ctx.quicktests import shell_exports
    from ctx.workspace import resolve_workspace

    with open(env_file, "a", encoding="utf-8") as h:
        h.write(shell_exports(resolve_workspace(Path(root))))


def main_session_start(flavor: str = "antigravity") -> int:
    """Entry point for ``ctx hook <flavor> session-start`` (and, on
    Antigravity, ``pre-invocation``). Runs the capability surface pre-flight
    ('bound before bloat') once, before the first turn, and injects a bounded
    advisory when the discretionary surface exceeds budget; then drains the
    relay. Fail-open: any error emits a no-op, never a blocked session.

    Antigravity (agy 1.5.5, observed live) has both events. SessionStart
    fires once, before the first model call, and a ``systemMessage`` step
    injected there stays in the conversation: a canary injected that way was
    obeyed in the answer of a later model call. So the once-per-session
    advisory rides SessionStart and is paid for once, and PreInvocation
    (before *every* model call) carries only what the relay has pending, as
    an ephemeral message. A payload without ``hookEventName`` comes from an
    agy older than 1.5.4, which may have no SessionStart; there PreInvocation
    keeps doing both, as before."""
    raw = _read_stdin_safe()
    if flavor == "claude-code" and os.environ.get("CLAUDE_ENV_FILE"):
        try:
            _claude_env(raw, os.environ["CLAUDE_ENV_FILE"])
        except Exception:  # fail-open: without it the test runs are the ordinary ones
            pass
    sys.stdout.write(_run_session_start(flavor, raw))
    sys.stdout.flush()
    return 0


def _run_post_tool_use(
    flavor: str = "antigravity", raw: str = "", *, cwd: str | None = None
) -> str:
    replacement: str | None = None
    nudge: str | None = None
    payload: dict[str, Any] = {}
    try:
        parsed = json.loads(raw) if raw.strip() else {}
        payload = _normalize_payload(parsed)
        _inject_cwd(payload, cwd)
        if flavor in ("hermes", "omp", "opencode", "dsh"):
            from ctx.native_hooks import normalize
            payload = normalize(flavor, payload)
    except Exception:
        payload = {}
    # Each stage gets its own block. The nudges are advisory; the emission
    # gate is the safety net, and a failure in an advisory governor must not
    # skip it (in the old single-try form it did — which is exactly the
    # fail-open the gate exists to prevent).
    try:
        # Navigation first: it targets a specific, high-cost wrong pattern;
        # emission is the ambient volume backstop.
        nudge = _navigation_nudge(payload) or _emission_nudge(payload)
    except Exception:
        nudge = None
    try:
        media_hint = _media_post_hint(payload, flavor)
        if media_hint:
            nudge = media_hint + ("\n" + nudge if nudge else "")
    except Exception:
        pass
    try:
        # Pure observation, in its own block for the same reason the nudges
        # are: it influences nothing this call returns, so it must never be
        # able to skip the gate below.
        _record_edit_outcome(payload, flavor)
    except Exception:
        pass
    try:
        # Post-edit diagnostic delta + 1-hop caller impact for native edits:
        # updates the session read ledger and returns compact additionalContext
        # ONLY when errors/resolutions/broken callers exist (0 bytes when clean).
        edit_delta_note = _post_edit_delta_context(payload, flavor)
        if edit_delta_note:
            nudge = edit_delta_note + ("\n" + nudge if nudge else "")
    except Exception:
        pass
    try:
        # Warm exploration LSP: pre-warms broker on first code Read/Grep and
        # attaches compact semantic context for high-signal symbol queries.
        explore_note = _explore_lsp_context(payload, flavor)
        if explore_note:
            if nudge and nudge.startswith("CTX_NAV_GOVERNOR:"):
                nudge = explore_note
            else:
                nudge = explore_note + ("\n" + nudge if nudge else "")
    except Exception:  # fail-open: warm exploration LSP must never block or skip the emission gate
        pass
    # The governance table decides whether this result is gated at all:
    # edits and skills are observed, exempt kinds are left alone, and
    # everything else -- including any tool name the table has never seen --
    # goes through the gate. Classification is pure and cannot raise past
    # this block; if it somehow does, the call is gated (fail closed).
    kind = "tool"
    post_route = "output_gate"
    try:
        name = str(payload.get("tool_name") or payload.get("toolName") or "")
        kind = _governed_kind(name, flavor, payload)
        post_route = _gov.stage_routes(kind, DIALECT_CAPS.get(flavor, {}), host=flavor)[1]
    except Exception:
        pass
    _GATE_STATS.clear()
    gated = kind not in _UNGATED_KINDS
    # Media (an image or PDF Read, an isImage shell result, any base64
    # payload) is never substituted into: a text digest there is schema-valid
    # and the host would take it as the image. Left exactly as produced.
    media = None
    # Only where the digest is shaped INTO the tool's own structure could it
    # land in an image field; hosts that substitute plain text gate as ever.
    # KNOWN LIMITATION (documented, unchanged from before this package): an
    # MCP tool returning image content blocks over the budget is replaced by
    # a text digest, so the model does not see the image; the bytes stay
    # retrievable through the digest's address. Media handling is its own
    # follow-up.
    if gated and flavor == "claude-code" and kind != "mcp":
        try:
            media = _media_reason(_tool_response(payload))
        except Exception:
            media = "unreadable"
        if media:
            gated = False
    # The relay is drained before the gate on Claude Code and Codex (they
    # always have a channel for it), so the nudge and relay text that travel
    # in the same additionalContext are inside the budget the result is held
    # to -- both by shaping below and by a fitted Read window in the gate.
    relay_text = ""
    relay_drained = False
    if flavor in ("claude-code", "codex"):
        try:
            relay_text, _ = _relay_drain(payload, flavor, "post-tool-use")
        except Exception:
            relay_text = ""
        relay_drained = True
    extra = sum(len(x.encode("utf-8", "replace")) + 1 for x in (nudge, relay_text) if x)
    if gated:
        try:
            # Universal emission gate: replace over-budget output with a digest.
            replacement = _emission_gate(payload, flavor, reserve=extra)
        except Exception:
            # _emission_gate is written not to raise; if it somehow does, the
            # result is still not released un-gated.
            replacement = (
                "[ctx gate-failed]\nCTX_EMISSION_GATE: the output gate raised; the "
                "raw result was withheld rather than emitted unbounded."
            )
    # Claude Code ignores a built-in tool's replacement that does not match
    # the tool's output shape, so the digest is fitted into that shape. MCP
    # results are not schema-validated and keep the plain string.
    updated_output: Any = replacement
    shape_context: str | None = None
    shaped = True
    budget = int(_GATE_STATS.get("threshold") or _MAX_TOOL_OUTPUT_BYTES_DEFAULT)
    window = _GATE_STATS.get("window")
    if replacement is not None and isinstance(window, tuple) and flavor == "claude-code":
        # A guard-bounded Read cut to fit: the file's own lines in the Read
        # result's own shape, the note (the replacement) beside it.
        updated_output, shape_context = window
    elif replacement is not None and flavor == "claude-code" and kind != "mcp":
        try:
            updated_output, shape_context, shaped = _shape_output(
                _tool_response(payload), replacement, budget - extra, _GATE_STATS.get("handle"))
        except Exception:
            updated_output, shape_context, shaped = None, None, False
        if not shaped:
            # Nothing valid fits: replacing would be ignored or exceed the
            # budget, so nothing is sent and the ledger says so.
            updated_output, shape_context = None, None
    try:
        raw_sz = _GATE_STATS.get("raw")
        decision = str(_GATE_STATS.get("decision") or ("observed" if not gated else "no_result"))
        if not gated and kind in ("control", "schema", "media"):
            decision = "exempt"
        if media:
            decision = "media_untouched"
            try:  # what reached the context, unbounded: the result as produced
                raw_sz = _jsize(_tool_response(payload))
            except Exception:
                raw_sz = None
        emitted_sz = raw_sz
        if replacement is not None:
            if not shaped:
                decision = "replace_unshaped"
            elif flavor == "claude-code" and kind != "mcp":
                # The measured size of what is actually sent, including any
                # nudge or relay text that shares the additionalContext.
                sent_context = "\n".join(x for x in (shape_context, nudge, relay_text) if x)
                emitted_sz = _jsize(updated_output) + len(sent_context.encode("utf-8", "replace"))
            else:
                emitted_sz = len(replacement.encode("utf-8", "replace"))
        elif isinstance(emitted_sz, int) and flavor in ("claude-code", "codex"):
            # Under budget the result passes as is, but any nudge or relay
            # text travels with it in additionalContext: count what was sent.
            rider = "\n".join(x for x in (nudge, relay_text) if x)
            emitted_sz += len(rider.encode("utf-8", "replace"))
        if not gated and kind == "skill":
            try:
                out, err = _normalize_tool_response(_tool_response(payload))
                raw_sz = emitted_sz = len(out.encode("utf-8", "replace")) + len(err.encode("utf-8", "replace"))
            except Exception:
                pass
        _note_coverage(_resolve_workspace_root(payload), flavor, "post", payload,
                       kind, post_route, decision, raw_sz, emitted_sz,
                       note=f"media:{media}" if media else None)
    except Exception:
        pass
    # The relay's report/advise delivery point, and it is deliberately drained
    # *here* rather than alongside the nudges: a drain marks its signals
    # delivered, so draining on a host that cannot carry the text would
    # silently consume the message. That is the one failure this whole channel
    # exists to prevent, so the drain is gated on there being a real channel
    # for it on this flavor, and pending signals simply wait for a stage that
    # has one. Interrupts are never delivered here — this stage cannot stop
    # anything, and an interrupt shown as advisory text has been demoted to a
    # suggestion. They wait for pre-tool-use.
    native = flavor in ("hermes", "omp", "opencode", "dsh")
    can_carry = flavor in ("claude-code", "codex") or (native and replacement is not None)
    if can_carry and not relay_drained:
        try:
            relay_text, _ = _relay_drain(payload, flavor, "post-tool-use")
        except Exception:
            relay_text = ""

    if native:
        if relay_text and replacement is not None:
            replacement = f"{replacement}\n\n{relay_text}"
        emitted = {"output": replacement} if replacement is not None else {}
    elif flavor == "claude-code":
        hso: dict[str, Any] = {"hookEventName": "PostToolUse"}
        if replacement is not None and updated_output is not None:
            hso["updatedToolOutput"] = updated_output
        context = "\n".join(x for x in (shape_context, nudge, relay_text) if x)
        if context:
            hso["additionalContext"] = context
        emitted: dict[str, Any] = {"hookSpecificOutput": hso} if len(hso) > 1 else {}
    elif flavor == "codex":
        # Codex PostToolUse substitutes the model-visible result via
        # {"decision":"block","reason":<text>}; additionalContext carries a
        # non-substituting nudge (https://learn.chatgpt.com/docs/hooks).
        emitted = {}
        if replacement is not None:
            emitted["decision"] = "block"
            emitted["reason"] = replacement
        chso: dict[str, Any] = {"hookEventName": "PostToolUse"}
        context = "\n".join(x for x in (nudge, relay_text) if x)
        if context:
            chso["additionalContext"] = context
        if len(chso) > 1:
            emitted["hookSpecificOutput"] = chso
    else:
        # Antigravity's published PostToolUse contract has only {} by default,
        # so the gate captures into the store and leaves the transcript alone.
        # Hosts that accept {"overwriteResult": ...} opt in via
        # CTX_ANTIGRAVITY_OVERWRITE_RESULT=1.
        if replacement is not None and _env_flag("CTX_ANTIGRAVITY_OVERWRITE_RESULT"):
            emitted = {"overwriteResult": replacement}
        else:
            emitted = {}
    return json.dumps(emitted, sort_keys=True) + "\n"


def main_post_tool_use(flavor: str = "antigravity") -> int:
    """Entry point for ``ctx hook <flavor> post-tool-use``. Reads one JSON
    payload on stdin, writes exactly one JSON object on stdout: either a
    no-op ``{}`` or a governor nudge (emission or navigation) in the host
    dialect."""
    sys.stdout.write(_run_post_tool_use(flavor, _read_stdin_safe()))
    sys.stdout.flush()
    return 0


def _run_post_tool_use_failure(
    flavor: str = "claude-code", raw: str = "", *, cwd: str | None = None
) -> str:
    payload: dict[str, Any] = {}
    try:
        parsed = json.loads(raw) if raw.strip() else {}
        payload = _normalize_payload(parsed)
        _inject_cwd(payload, cwd)
        payload.setdefault("hook_event_name", "PostToolUseFailure")
    except Exception:
        payload = {}
    try:
        _record_edit_outcome(payload, flavor)
    except Exception:
        pass
    try:
        name = str(payload.get("tool_name") or payload.get("toolName") or "")
        if name:
            kind = _governed_kind(name, flavor, payload)
            size = len(str(payload.get("error") or "").encode("utf-8", "replace"))
            _note_coverage(_resolve_workspace_root(payload), flavor, "post_failure",
                           payload, kind, "observe", "failed", size, size)
    except Exception:
        pass
    context = None
    try:
        context = _failure_evidence(payload, flavor)
    except Exception as exc:
        try:
            _note_guard_failure(_resolve_workspace_root(payload), op="post_failure",
                                stage="evidence", exc=exc)
        except Exception:
            pass
    if context:
        return json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolUseFailure", "additionalContext": context}},
            sort_keys=True) + "\n"
    return "{}\n"


def main_post_tool_use_failure(flavor: str = "claude-code") -> int:
    """Entry point for ``ctx hook <flavor> post-tool-use-failure``.

    Claude Code fires PostToolUse only for tools that succeeded; a failed
    tool -- an edit whose ``old_string`` matched nothing, a command that
    exited non-zero -- fires PostToolUseFailure instead, whose contract can
    add context but cannot replace the result. So this stage observes -- it
    records the edit outcome (the failure half of the edit ledger, which
    PostToolUse alone can never see) and one coverage row with the failure
    text's size, so failure output shows up as the ungoverned bytes it is --
    and, for an over-budget shell failure, adds the stored output's digest
    and evidence map as ``additionalContext`` (:func:`_failure_evidence`).
    Writes ``{}`` otherwise; every error is swallowed.
    """
    sys.stdout.write(_run_post_tool_use_failure(flavor, _read_stdin_safe()))
    sys.stdout.flush()
    return 0


#: The failure path digests at most this much of a host-saved output: the
#: hook must stay fast, and a larger file is still addressable by the host.
_FAILURE_FULL_MAX = 8 * 1024 * 1024


def _failure_full_output(payload: dict[str, Any]) -> str | None:
    """The full output Claude Code saved for this failed call, from the
    HOST-PROVIDED location only (``tool_response.persistedOutputPath`` and
    ``persistedOutputSize``, checked exactly as :func:`_host_full_output`
    checks them) and at most ``_FAILURE_FULL_MAX`` bytes; never a path the
    output text mentions."""
    tr = payload.get("tool_response")
    if not isinstance(tr, dict):
        return None
    size = tr.get("persistedOutputSize")
    if not isinstance(size, int) or size > _FAILURE_FULL_MAX:
        return None
    return _host_full_output(payload, tr)


def _failure_evidence(payload: dict[str, Any], flavor: str) -> str | None:
    """Additional context for a failed shell command on Claude Code.

    A command that exits non-zero reaches only PostToolUseFailure, which can
    add context but not replace the output. When the failure text (or the
    full output Claude Code saved, at the location the host provides) is
    over the output budget, the output is stored like the gate stores it and its digest --
    header with the ``run:`` handle, the evidence map, next steps -- is added.
    A ``ctx run`` digest is already that, so it is left alone."""
    if flavor != "claude-code":
        return None
    name = str(payload.get("tool_name") or payload.get("toolName") or "")
    if name != "Bash":
        return None
    text = str(payload.get("error") or "")
    if "[ctx " in text and _ran_ctx(payload):
        return None
    ws_root = _resolve_workspace_root(payload)
    if not ws_root:
        return None
    policy = _load_guard_policy(ws_root)
    if str(policy.get("mode")) == "advisory":
        return None
    threshold = int(policy.get("max_tool_output_bytes", _MAX_TOOL_OUTPUT_BYTES_DEFAULT))
    host_copy = _failure_full_output(payload)
    full = host_copy or text
    command = _tool_command(payload)
    hint = None
    if host_copy is None and _failure_text_cut(text) and command and not _ran_ctx(payload):
        hint = _failure_cut_hint(ws_root, text, command)
    if len(full.encode("utf-8", "replace")) <= threshold:
        return hint
    from ctx.digest import digest_output
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(ws_root)
    store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    digest, _short = digest_output(store, ws, name, full, "", is_error=True,
                                   argv=_command_argv(command), contained=False,
                                   producer=_relay_subscriber(flavor, payload), picker=True)
    from ctx.digest.compact import has_error_map

    if not has_error_map(digest):
        return hint
    return ((hint + "\n" if hint else "")
            + "[ctx] this failed command's output is stored; its digest and evidence map:\n"
            + digest)


#: A failure text at least this long that ends mid-line, with no host copy,
#: was cut by the host (observed: Claude Code passes "Exit code N" plus the
#: first ~10,000 characters and keeps nothing else).
_FAILURE_CUT_MIN_BYTES = 8000
_EXIT_PREFIX_RE = re.compile(r"\AExit code -?\d+\n")
_FAILURE_CUT_LESSON = "failure output cut by the host"


def _failure_text_cut(text: str) -> bool:
    return (len(text.encode("utf-8", "replace")) >= _FAILURE_CUT_MIN_BYTES
            and not text.endswith("\n"))


def _failure_cut_hint(ws_root: str, text: str, command: str) -> str | None:
    """One line, once per session (lesson decay): the host passed only the
    first N characters, and `ctx run` would keep all of it -- an option, not
    an instruction."""
    try:
        from ctx.engagement import note_taught

        if not note_taught(ws_root, _FAILURE_CUT_LESSON):
            return None
    except Exception:
        return None
    shown = len(_EXIT_PREFIX_RE.sub("", text, count=1))
    return (f"[ctx] The host passed only the first {shown:,} characters of this output. "
            f"If it is safe to run again, `{_capture_command(command)}` keeps all of it, "
            "with a map of every error-like line.")


def _internal_error_setting(
    ws_root: str | None, policy: dict[str, Any] | None
) -> str:
    """What ``[guard] internal_error`` says: ``"deny"``, ``"allow"``, or
    ``"unknown"`` when we could not find out what the user asked for.

    ``deny`` is checked first and unconditionally: an explicit fail-closed
    choice must never be downgraded by a later error in reading the rest of
    the file. ``unknown`` covers a ctx.toml that is present but unreadable or
    unparseable, an unrecognised value, and a policy load that raised — cases
    where the old code silently answered "allow", i.e. inverted the knob under
    exactly the condition it exists for.
    """
    if policy is None:
        try:
            policy = _load_guard_policy(ws_root)
        except Exception:
            return "unknown"
    try:
        value = str(policy.get("internal_error", "allow"))
        source = str(policy.get("_guard_config", "default"))
    except Exception:
        return "unknown"
    if value == "deny":
        return "deny"
    if source == "failed":
        return "unknown"  # the file exists but we cannot read their choice
    if value == "allow":
        return "allow"
    return "unknown"  # a value we do not model is not a licence to allow


def _internal_error_decision(
    ws_root: str | None,
    policy: dict[str, Any] | None,
    stage: str,
    exc: BaseException,
) -> dict[str, str]:
    """Turn an internal guard error into a decision, with a signal.

    Three answers, never a blanket allow:

    * ``deny``    — configured fail-closed; honoured even if the failure was
      in loading the policy itself.
    * ``allow``   — configured (or defaulted, i.e. no ctx.toml at all)
      availability-safe; SPEC §10.2.
    * ``force_ask`` — we could not determine what was configured. Neither
      silently allowing nor hard-denying is honest here, so the unknown is
      handed to the human, which is this guard's existing idiom for
      "unknown bound" (``unknown_command = "force_ask"``).
    """
    _note_guard_failure(ws_root, op="pre_tool_use", stage=stage, exc=exc)
    setting = _internal_error_setting(ws_root, policy)
    if setting == "deny":
        return _deny("CTX_CONTEXT_GUARD: internal guard error (fail-closed policy)")
    if setting == "unknown":
        return _force_ask(
            "CTX_CONTEXT_GUARD: internal guard error and the configured "
            "[guard] internal_error policy could not be read, so the guard "
            "cannot tell whether you asked to fail open or closed. Fix or "
            "remove ctx.toml, or re-run to confirm this call."
        )
    return dict(DECISION_ALLOW)


def _is_ctx_call(payload: dict[str, Any]) -> bool:
    """Is the tool call about to run a ``ctx`` command?

    An interrupt tells the agent to go read an address. Denying the very
    call that would resolve it deadlocks the agent against the message, so
    ctx invocations are exempt — the interrupt is still delivered, it just
    does not block the one action it is asking for.
    """
    name = str(payload.get("tool_name") or payload.get("toolName") or "")
    if _is_ctx_mcp_tool(name):
        return True
    return _ran_ctx(payload)


def _apply_relay_interrupt(
    decision: dict[str, Any] | None,
    payload: dict[str, Any],
    flavor: str,
    ws_root: str | None,
) -> dict[str, Any] | None:
    """Turn a queued relay interrupt into a stop at this tool-call boundary.

    This is the strongest form of "interrupt" that exists across hook hosts,
    and the module docstring of :mod:`ctx.stream_rules` explains why there is
    no stronger one: a PreToolUse hook cannot observe assistant tokens, so
    nothing here can abort a request mid-stream. What it *can* do is refuse
    the next tool call and say why, naming the address the sender wants read.

    ``force_ask``, not ``deny``: a peer harness is not a safety authority,
    and a wrong interrupt should cost a confirmation rather than a hard
    refusal. A decision that already denies is left alone — the guard's own
    verdict outranks a peer's.
    """
    if decision is not None and decision.get("decision") == "deny":
        return decision
    if _is_ctx_call(payload):
        # Still drain, so the message is not re-delivered forever; just do
        # not let it block the call that resolves it.
        _relay_drain(payload, flavor, "pre-tool-use", ws_root)
        return decision

    text, signals = _relay_drain(payload, flavor, "pre-tool-use", ws_root)
    if not signals:
        return decision
    reason = (
        "CTX_RELAY_INTERRUPT: another harness asked you to stop and read "
        "this before continuing.\n" + text
    )
    updated = dict(decision or {"decision": "allow"})
    updated["decision"] = "force_ask"
    updated["reason"] = reason
    # A rewrite and an interrupt are contradictory instructions for one call.
    # The interrupt is the newer information, so it wins and the rewrite is
    # dropped rather than smuggled through alongside a stop.
    updated.pop("rewrite", None)
    return updated


def _run_pre_tool_use(
    flavor: str = "antigravity", raw: str = "", *, cwd: str | None = None
) -> str:
    payload: dict[str, Any] = {}
    ws_root: str | None = None
    policy: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None

    try:
        parsed = json.loads(raw) if raw.strip() else {}
        payload = _normalize_payload(parsed)
        _inject_cwd(payload, cwd)
        if flavor in ("hermes", "omp", "opencode", "dsh"):
            from ctx.native_hooks import normalize
            payload = normalize(flavor, payload)
    except Exception as exc:
        # A payload we cannot read is still an internal error: route it
        # through the policy rather than assuming it was harmless.
        decision = _internal_error_decision(None, None, "input", exc)

    if decision is None:
        try:
            ws_root = _resolve_workspace_root(payload)
            # Loaded ONCE per hook call and threaded into classify(), which
            # used to load it a second time from the same cache.
            policy = _load_guard_policy(ws_root)
            # Runtime dialect capability, never cached in the repo policy.
            # Only hosts that can replace PostToolUse output may take the
            # speculative-native fast path.
            policy["_output_substitution"] = _effective_output_substitution(flavor)
            # Which host's native-tool table classifies this call.
            policy["_flavor"] = flavor
        except Exception as exc:
            decision = _internal_error_decision(ws_root, None, "policy", exc)

    if decision is None:
        try:
            decision = classify(payload, policy)
        except Exception as exc:
            decision = _internal_error_decision(ws_root, policy, "classify", exc)

    decision = _host_allow_keeps_base(decision, payload, flavor, ws_root)

    try:
        decision = _apply_relay_interrupt(decision, payload, flavor, ws_root)
    except Exception:
        # An advisory channel must never be able to change a guard decision
        # by failing. Leave the classified decision exactly as it stands.
        pass

    decision = _rewrite_stays_in_workspace(decision, payload, ws_root)
    if flavor == "claude-code":
        decision = _claude_permission_gate(decision, payload, ws_root, policy)
    elif flavor == "codex":
        decision = _codex_gate(decision, payload, ws_root, policy)

    if flavor in ("hermes", "omp", "opencode", "dsh"):
        from ctx.native_hooks import decision_for
        emitted = decision_for(flavor, decision)
    elif flavor == "codex":
        emitted = _to_codex_schema(decision)
    elif flavor == "claude-code":
        emitted = claude_code_pre_tool_use_output(_to_claude_code_schema(decision), decision)
    else:
        try:
            emitted = _to_antigravity_schema(decision, payload, ws_root)
        except Exception as exc:
            # This host reads a bare {} as a deny, so even a failed emitter
            # answers with an explicit decision, per the internal-error policy.
            try:
                emitted = _to_antigravity_schema(
                    _internal_error_decision(ws_root, policy, "emit", exc))
            except Exception:
                emitted = dict(DECISION_ALLOW)

    # Coverage ledger: observation only, after the decision is final (the
    # Antigravity emitter records on the decision what it actually sent).
    _note_pre_coverage(payload, flavor, ws_root, policy, decision)

    return json.dumps(emitted, sort_keys=True) + "\n"


def main_pre_tool_use(flavor: str = "antigravity") -> int:
    """Entry point for ``ctx hook <flavor> pre-tool-use``. Reads one JSON
    payload on stdin, writes exactly one JSON decision on stdout.

    Flavors: ``antigravity`` (spec schema) and ``claude-code``
    (hookSpecificOutput schema). Classification logic is identical.

    Each stage (read input, load policy, classify) is its own narrow ``try``
    so an error is attributable instead of collapsing into one blanket allow,
    and so the configured internal-error policy is loaded on a path that
    cannot be skipped by an earlier failure.
    """
    sys.stdout.write(_run_pre_tool_use(flavor, _read_stdin_safe()))
    sys.stdout.flush()
    return 0


def dispatch_hook(
    flavor: str, stage: str, raw: str, *, cwd: str | None = None
) -> str:
    """Thread-safe hook dispatcher taking raw JSON stdin and returning serialized output."""
    if stage == "pre-tool-use":
        return _run_pre_tool_use(flavor, raw, cwd=cwd)
    if stage == "post-tool-use":
        return _run_post_tool_use(flavor, raw, cwd=cwd)
    if stage == "post-tool-use-failure":
        return _run_post_tool_use_failure(flavor, raw, cwd=cwd)
    if stage in ("session-start", "pre-invocation"):
        return _run_session_start(flavor, raw, cwd=cwd)
    if stage == "session-end":
        from ctx.carry import run_leave

        return run_leave(raw, cwd=cwd)
    if stage == "user-prompt-submit":
        from ctx.task_context import run_prompt

        return run_prompt(flavor, raw, cwd=cwd)
    return '{"decision":"allow"}\n'
