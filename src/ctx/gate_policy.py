"""Unified payload-aware emission and passthrough gate policy.

Single source of truth for inline/emission thresholds across:
  - ``ctx.hook._emission_gate`` (PostToolUse universal output gate)
  - ``ctx.toolresult._inline_thresholds`` (SDK / ``--json`` command results)
  - ``ctx.commands.execute._passthrough_fits`` (``ctx run --passthrough``)
  - ``ctx.surface_gateway._bound_result`` (MCP gateway backend results)

Design constraints:
  - **Hot-path safe:** imported by ``ctx.hook`` on every tool call. Imports ONLY
    ``json``, ``math``, ``os``, ``re``, ``shlex``, ``time``, ``ctx.proxywindow``,
    and ``ctx.sessiondir`` (no ``typing``, ``dataclasses``, ``pathlib``,
    ``inspect``, ``ast``, ``subprocess``, or ``Store``/``digest``).
  - **Raise direction + shadow-price pressure:** widens defaults (24–32 KiB)
    for high-value evidence (explicit projections, failing non-flood outputs,
    starvation-latched commands, high turn carriage) when unpressured and not
    explicitly capped; tightens cleanly via a continuous shadow-price factor
    ``(r_write + H * r_read) / (r_write + H * r_read + lambda(budget_pct))``.
  - **Protect direct answers:** ``Read``, ``Grep``, ``Glob``, ``cat``, ``sed``,
    ``git diff``, and ``git show`` are NEVER lowered below the base cap.
  - **Opt-in verdict lowering:** off by default; when explicitly enabled,
    verdict commands (tests, builds, lints) lower only when complete structured
    coverage is verified.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import time

from ctx.proxywindow import budget_pct, finite_number, pressure_factor, read_window_doc
from ctx.sessiondir import session_reads_dir

DEFAULT_INLINE_BYTES = 16384
DEFAULT_INLINE_LINES = 240
DEFAULT_TOOL_OUTPUT_BYTES = 16384
DEFAULT_RESULT_TOKENS = 1200
DEFAULT_PRESSURE_PCT = 70

RAISE_STANDARD_MAX_BYTES = 24576
RAISE_PROJECTION_MAX_BYTES = 32768
RAISE_DENSE_MAX_BYTES = 32768
RAISE_ERROR_MAX_BYTES = 24576

FLOOD_CAP_BYTES = 8192
FLOOD_CAP_LINES = 120
MIN_VERDICT_BYTES = 6144

DEFAULT_R_WRITE = 1.25
DEFAULT_R_READ = 0.10
DEFAULT_HORIZON = 20

GATE_TELEMETRY_FILENAME = "gate-telemetry.jsonl"
GATE_TELEMETRY_SCHEMA = "ctx.gate-telemetry/v1"
_TELEMETRY_MIN_BYTES = 4096

_PROJECTION_PROGS = frozenset({
    "python", "python3", "jq", "awk", "gawk", "pdftotext", "perl", "ruby", "node",
})
_FLOOD_PROGS = frozenset({
    "ps", "top", "env", "printenv", "dmesg", "journalctl", "find",
})
_READ_ANSWER_TOOLS = frozenset({
    "read", "read_file", "view_file", "readmanyfiles",
    "grep", "grep_search", "glob", "glob_search", "find_by_name", "codebase_search",
})
_VERDICT_PROGS = frozenset({
    "pytest", "py.test", "unittest", "jest", "vitest", "mocha",
    "make", "ninja", "cmake", "ruff", "flake8", "mypy", "pyright",
    "eslint", "tsc", "pip", "pip3", "uv",
})
_CARGO_VERDICT_SUBS = frozenset({"test", "check", "build", "clippy", "bench"})
_GO_VERDICT_SUBS = frozenset({"test", "build", "vet"})
_JS_VERDICT_SUBS = frozenset({"test", "build", "install", "ci", "lint", "check"})
_PY_MOD_VERDICT = frozenset({"pytest", "py.test", "unittest", "mypy", "ruff", "flake8", "pip"})

_WRAPPERS = frozenset({
    "env", "sudo", "doas", "nice", "nohup", "time", "stdbuf", "timeout",
    "command", "xvfb-run", "bwrap",
})
_BWRAP_TWO_ARG_FLAGS = frozenset({
    "--bind", "--ro-bind", "--dev-bind", "--bind-try", "--ro-bind-try",
    "--dev-bind-try", "--symlink", "--setenv", "--chmod", "--file",
    "--bind-data", "--ro-bind-data", "--userns-block-fd", "--info-fd",
    "--json-status-fd",
})
_BWRAP_ONE_ARG_FLAGS = frozenset({
    "--proc", "--dev", "--tmpfs", "--mqueue", "--dir", "--remount-ro",
    "--chdir", "--hostname", "--unsetenv", "--lock-file", "--sync-fd",
    "--seccomp", "--add-seccomp-fd", "--block-fd", "--uid", "--gid",
    "--perms", "--size", "--cap-add", "--cap-drop", "--args",
})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
#: env's short options that take a value: GNU's (coreutils 9.4 ``-u NAME``,
#: ``-C DIR``, ``-S STRING``; ``-a ARG`` from 9.5) and the BSD ones GNU does
#: not have (``-P ALTPATH`` on macOS and FreeBSD, ``-L``/``-U USER[/CLASS]``
#: on FreeBSD; GNU env rejects them, so the line reads nothing there). The
#: rest of the word, or else the next word, is the value, as for any getopt
#: cluster (``-iC sub``).
_ENV_SHORT_VALUED = frozenset("uCSaPLU")
#: GNU env's long options: name -> whether it takes a value as the next word
#: when none is attached with ``=`` (the signal options take one only so).
_ENV_LONG: dict[str, bool] = {
    "ignore-environment": False, "null": False, "unset": True, "chdir": True,
    "split-string": True, "argv0": True, "block-signal": False,
    "default-signal": False, "ignore-signal": False, "list-signal-handling": False,
    "debug": False, "help": False, "version": False,
}


#: Wrappers whose own options come before the program, read as getopt
#: reads them (a cluster ends at a letter that takes a value, which is the
#: rest of the word or else the next word; ``--`` ends them; a long option
#: may be any abbreviation getopt_long takes): the short letters that take
#: a value, and each long option with whether it takes the next word as its
#: value when none is attached with ``=``. Without this ``sudo -n cat f``
#: was read as the program ``-n``, and the advice to run it named ``ctx run
#: -- -n cat f``. sudo 1.9 (``parse_args.c``), OpenBSD doas, GNU time 1.9.
_WRAPPER_GETOPT: dict[str, tuple[frozenset[str], dict[str, bool]]] = {
    "sudo": (frozenset("aCcDgpRrTtUu"), {
        "askpass": False, "auth-type": True, "background": False, "bell": False,
        "close-from": True, "login-class": True, "chdir": True, "preserve-env": False,
        "edit": False, "group": True, "set-home": False, "help": False, "host": True,
        "login": False, "remove-timestamp": False, "reset-timestamp": False, "list": False,
        "non-interactive": False, "no-update": False, "preserve-groups": False,
        "prompt": True, "chroot": True, "role": True, "stdin": False, "shell": False,
        "type": True, "command-timeout": True, "other-user": True, "user": True,
        "version": False, "validate": False}),
    "doas": (frozenset("aCu"), {}),
    "time": (frozenset("fo"), {"append": False, "format": True, "help": False,
                               "output": True, "portability": False, "quiet": False,
                               "verbose": False, "version": False}),
}
#: The options of each :data:`_WRAPPER_GETOPT` wrapper that the hook looks
#: through to the program: they change who runs it, what it is given or how
#: sudo asks for a password, not which program runs or where. Any other
#: option keeps the wrapper as the program, as before these were read
#: (an unknown program: asked about). sudo's ``-s``/``--shell`` and
#: ``-i``/``--login`` run a root shell (and ``-i`` runs the program from
#: the target user's home), ``-e`` runs an editor, ``-A``/``--askpass``
#: runs the program ``SUDO_ASKPASS`` names, ``-R``/``--chroot`` the program
#: found inside a directory, ``-b`` runs it in the background, and ``-l``,
#: ``-v``, ``-k``, ``-K``, ``-h``, ``-V`` (``-U``, ``-a``, ``--host``) list,
#: validate, help or pick a host or an authentication program; doas's
#: ``-s``, ``-a``, ``-C`` and ``-L`` the same; time's ``-V``/``--help``
#: run nothing, and its ``-o FILE``/``--output`` and ``-a``/``--append``
#: write a file (``time -o .env true`` overwrites ``.env``) that no rule
#: here judges as written: the line stays time's, and a secret path among
#: its words is asked about as one.
_WRAPPER_THROUGH: dict[str, frozenset[str]] = {
    "sudo": frozenset({
        "n", "E", "H", "P", "S", "B", "N", "u", "g", "p", "C", "T", "D", "r", "t", "c",
        "non-interactive", "preserve-env", "set-home", "preserve-groups", "stdin", "bell",
        "no-update", "user", "group", "prompt", "close-from", "command-timeout", "chdir",
        "role", "type", "login-class"}),
    "doas": frozenset({"n", "u"}),
    "time": frozenset({"f", "p", "q", "v", "format", "portability", "quiet", "verbose"}),
}


def wrapper_short_valued(prog: str) -> frozenset[str] | None:
    """The short options of wrapper ``prog`` that take a value, when its
    options are modelled (:data:`_WRAPPER_GETOPT`), else None."""
    entry = _WRAPPER_GETOPT.get(prog)
    return entry[0] if entry is not None else None


def wrapper_long_option(prog: str, name: str) -> tuple[str | None, bool]:
    """``(full name, takes the next word)`` for ``--NAME`` of wrapper
    ``prog`` (``name`` without ``--`` or ``=VALUE``), resolving an
    abbreviation as getopt_long does; ``(None, False)`` when ``prog``'s
    options are not modelled or ``name`` is none of them."""
    longs = _WRAPPER_GETOPT[prog][1] if prog in _WRAPPER_GETOPT else {}
    matches = [full for full in longs if full.startswith(name)] if name else []
    full = name if name in longs else (matches[0] if len(matches) == 1 else None)
    return full, bool(full is not None and longs[full])


def wrapper_options_end(prog: str, argv: list[str], i: int) -> int | None:
    """Index of the program after the options of wrapper ``prog`` (one of
    :data:`_WRAPPER_GETOPT`), ``argv[i]`` being the first word after it;
    None when one of them is not an option the hook looks through
    (:data:`_WRAPPER_THROUGH`: ``sudo -s``, ``sudo -A``, ``sudo -R DIR``),
    or not one ``prog`` has (an unknown letter, an ambiguous abbreviation)."""
    short = _WRAPPER_GETOPT[prog][0]
    through = _WRAPPER_THROUGH[prog]
    while i < len(argv):
        word = argv[i]
        if word == "--":
            return i + 1
        if not word.startswith("-") or word == "-":
            return i
        i += 1
        if word.startswith("--"):
            name, eq, _value = word[2:].partition("=")
            full, valued = wrapper_long_option(prog, name)
            if full is None or full not in through:
                return None
            if valued and not eq:
                i += 1
            continue
        for j in range(1, len(word)):
            if word[j] not in through:
                return None
            if word[j] in short:
                if j + 1 == len(word):
                    i += 1  # the value is the next word
                break
    return i


def _env_options_end(argv: list[str], i: int) -> int | None:
    """Index of the first word after ``env``'s options and assignments,
    ``argv[i]`` being the first word after ``env``; None when ``-S``/
    ``--split-string`` is among them: env then splits that string into the
    program and its first arguments, so no word of the line names the
    program by itself. None too for BSD ``-P ALTPATH``: env looks for the
    program in ALTPATH (``env -P ./bin head`` runs ``./bin/head``), so the
    word that names it does not say which file runs."""
    end, _chdir, altpath = env_options(argv, i)
    return None if altpath else end


def env_options(argv: list[str], i: int) -> tuple[int | None, str | None, bool]:
    """``(end, chdir, altpath)`` for the ``env`` whose first argument is
    ``argv[i]``: the index of the first word after its options and
    assignments (None with ``-S``/``--split-string``), the directory env
    runs the program in when ``-C``/``--chdir`` names one (in any spelling:
    ``-C DIR``, ``-CDIR``, a cluster such as ``-iC DIR``, ``--chdir[=]DIR``
    and its abbreviations; the last one given, as env takes it), else None,
    and whether BSD ``-P ALTPATH`` names where to look for the program. A
    relative directory is relative to where env starts."""
    options = True
    altpath = False
    chdir: str | None = None
    while i < len(argv):
        word = argv[i]
        if _ENV_ASSIGN_RE.match(word):
            i += 1
            continue
        if not options or not word.startswith("-") or word == "-":
            if word == "-" and options:
                i += 1  # `env -`: the same as -i
                continue
            return i, chdir, altpath
        i += 1
        if word == "--":
            options = False
            continue
        if word.startswith("--"):
            name, eq, value = word[2:].partition("=")
            matches = [full for full in _ENV_LONG if full.startswith(name)] if name else []
            full = name if name in _ENV_LONG else (matches[0] if len(matches) == 1 else None)
            if full == "split-string":
                return None, chdir, altpath
            if full is not None and _ENV_LONG[full] and not eq:
                value = argv[i] if i < len(argv) else ""
                i += 1
            if full == "chdir":
                chdir = value
            continue
        for j in range(1, len(word)):
            letter = word[j]
            if letter == "S":
                return None, chdir, altpath
            altpath = altpath or letter == "P"
            if letter in _ENV_SHORT_VALUED:
                value = word[j + 1:]
                if not value:
                    value = argv[i] if i < len(argv) else ""
                    i += 1  # the value is the next word
                if letter == "C":
                    chdir = value
                break
    return i, chdir, altpath


class GateDecision:
    """Immutable threshold decision emitted by :func:`resolve_gate`."""

    __slots__ = (
        "threshold_bytes",
        "threshold_lines",
        "intent",
        "direction",
        "shadow_lambda",
        "budget_pct",
        "carriage_tokens",
        "dense",
        "verdict_candidate_bytes",
    )

    def __init__(
        self,
        *,
        threshold_bytes: int,
        threshold_lines: int,
        intent: str,
        direction: str,
        shadow_lambda: float = 0.0,
        budget_pct: float | None = None,
        carriage_tokens: int = 0,
        dense: bool = False,
        verdict_candidate_bytes: int = 0,
    ) -> None:
        object.__setattr__(self, "threshold_bytes", int(threshold_bytes))
        object.__setattr__(self, "threshold_lines", int(threshold_lines))
        object.__setattr__(self, "intent", str(intent))
        object.__setattr__(self, "direction", str(direction))
        object.__setattr__(self, "shadow_lambda", float(shadow_lambda))
        object.__setattr__(self, "budget_pct", budget_pct)
        object.__setattr__(self, "carriage_tokens", int(carriage_tokens))
        object.__setattr__(self, "dense", bool(dense))
        object.__setattr__(self, "verdict_candidate_bytes", int(verdict_candidate_bytes))

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("GateDecision is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("GateDecision is immutable")

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, GateDecision):
            return NotImplemented
        return all(
            getattr(self, k) == getattr(other, k) for k in self.__slots__
        )

    def __repr__(self) -> str:
        args = ", ".join(f"{k}={getattr(self, k)!r}" for k in self.__slots__)
        return f"GateDecision({args})"


def unwrap_argv(argv: list[str]) -> list[str]:
    """Strip wrapper programs, env assignments, and their option arguments."""
    i = 0
    while i < len(argv):
        tok = argv[i]
        prog = os.path.basename(tok)
        if _ENV_ASSIGN_RE.match(tok):
            i += 1
            continue
        if prog in _WRAPPERS:
            i += 1
            if prog == "bwrap":
                if "--" in argv[i:]:
                    i = argv.index("--", i) + 1
                else:
                    while i < len(argv) and argv[i].startswith("-"):
                        flag = argv[i]
                        if flag in _BWRAP_TWO_ARG_FLAGS:
                            i += 3
                        elif flag in _BWRAP_ONE_ARG_FLAGS:
                            i += 2
                        else:
                            i += 1
            elif prog == "timeout":
                while i < len(argv) and argv[i].startswith("-"):
                    i += 2 if argv[i] in ("-k", "-s", "--signal", "--kill-after") else 1
                if i < len(argv):
                    i += 1
            elif prog in ("stdbuf", "nice", "nohup", "xvfb-run"):
                while i < len(argv) and argv[i].startswith("-"):
                    i += 2 if argv[i] in ("-n", "--adjustment", "-s", "-a") else 1
            elif prog == "env":
                end = _env_options_end(argv, i)
                if end is None:
                    return argv[i - 1:]  # `env -S`: the program is env's to find
                i = end
            elif prog in _WRAPPER_GETOPT:
                end = wrapper_options_end(prog, argv, i)
                if end is None or (end > i and not unwrap_argv(argv[end:])):
                    # An option the hook does not look through (`sudo -s`,
                    # `sudo -A`, `sudo -R DIR`), or options and no program
                    # (`sudo -i`, `sudo -n env`): the wrapper is the program.
                    return argv[i - 1:]
                i = end
            continue
        break
    return argv[i:]


def _unwrap_shell_command(cmd_str: str) -> tuple[str, list[str]]:
    """Return ``(normalized_cmd_str, leading_argv)`` after unwrapping wrappers & ``cd ... &&``."""
    s = (cmd_str or "").strip()
    if not s:
        return "", []
    try:
        lead_argv = shlex.split(s)
    except ValueError:
        lead_argv = None
    if lead_argv:
        unwrapped = unwrap_argv(lead_argv)
        if not unwrapped and os.path.basename(lead_argv[0]) == "env":
            unwrapped = ["env"]
        if unwrapped != lead_argv:
            s = shlex.join(unwrapped)
    for sep in ("&&", ";"):
        if s.startswith("cd ") and sep in s:
            head_seg, rest_seg = s.split(sep, 1)
            if head_seg.strip().startswith("cd ") and rest_seg.strip():
                s = rest_seg.strip()
                break
    try:
        split_s = shlex.split(s)
    except ValueError:
        split_s = s.split()
    argv = unwrap_argv(split_s)
    if not argv and split_s and os.path.basename(split_s[0]) == "env":
        argv = ["env"]
    return s, argv


def is_verdict_command(cmd_str: str, _depth: int = 0) -> bool:
    """True when ``cmd_str`` is a test/build/lint/install verdict command."""
    if _depth > 4:
        return False
    s, argv = _unwrap_shell_command(cmd_str)
    if not argv:
        return False
    prog = os.path.basename(argv[0])
    if prog in ("bash", "sh", "zsh", "dash") and len(argv) >= 3 and argv[1] in ("-c", "-lc"):
        return is_verdict_command(argv[2], _depth + 1)
    if prog in _VERDICT_PROGS:
        return True
    if prog in ("python", "python3") and len(argv) >= 3 and argv[1] == "-m":
        return os.path.basename(argv[2]) in _PY_MOD_VERDICT
    if prog == "cargo" and len(argv) >= 2:
        return argv[1] in _CARGO_VERDICT_SUBS
    if prog == "go" and len(argv) >= 2:
        return argv[1] in _GO_VERDICT_SUBS
    if prog in ("npm", "pnpm", "yarn") and len(argv) >= 2:
        if argv[1] in _JS_VERDICT_SUBS:
            return True
        if argv[1] == "run" and len(argv) >= 3:
            sub = argv[2].lower()
            return any(tok in sub for tok in ("test", "build", "lint", "check", "typecheck"))
    return False


def command_intent(
    cmd_str: str,
    *,
    tool_name: str = "",
    mode: str = "gate",
    _depth: int = 0,
) -> str:
    """Classify tool/command intent into ``projection | flood | verdict | read | standard``.

    ``mode='legacy'`` reproduces the historical ``toolresult._command_intent``
    surface (``projection | flood | standard``). ``mode='gate'`` protects direct
    answer tools/commands (``Read``, ``Grep``, ``Glob``, ``cat``, ``sed``,
    ``git diff``, ``git show``) as ``'read'`` and distinguishes ``'verdict'``.
    """
    try:
        if _depth == 0 and tool_name:
            low = tool_name.strip().lower()
            leaf = low.rsplit("__", 1)[-1]
            if low in _READ_ANSWER_TOOLS or leaf in _READ_ANSWER_TOOLS:
                return "read"

        if _depth > 4:
            return "standard"
        s, argv = _unwrap_shell_command(cmd_str)
        if not s:
            return "standard"
        if argv:
            uprog = os.path.basename(argv[0])
            if (
                uprog in ("bash", "sh", "zsh", "dash")
                and len(argv) >= 3
                and argv[1] in ("-c", "-lc")
            ):
                return command_intent(argv[2], mode=mode, _depth=_depth + 1)

        if "|" in s:
            tail_seg = s.rsplit("|", 1)[-1].strip()
            try:
                tail_argv = shlex.split(tail_seg)
            except ValueError:
                tail_argv = tail_seg.split()
            if tail_argv:
                tprog = os.path.basename(tail_argv[0])
                if tprog in _PROJECTION_PROGS or tprog in ("head", "tail", "wc"):
                    return "projection"

        if not argv:
            return "standard"
        prog = os.path.basename(argv[0])
        if prog in _PROJECTION_PROGS:
            # `python -m pytest` is a verdict command in gate mode, not a projection.
            if (
                mode == "gate"
                and prog in ("python", "python3")
                and len(argv) >= 3
                and argv[1] == "-m"
                and os.path.basename(argv[2]) in _PY_MOD_VERDICT
            ):
                return "verdict"
            return "projection"
        if prog in _FLOOD_PROGS:
            return "flood"
        if prog == "git" and len(argv) >= 2:
            sub = argv[1]
            if mode == "legacy":
                if sub in ("log", "diff", "show", "status", "branch", "rev-parse", "remote"):
                    return "flood"
            else:
                if sub in ("diff", "show"):
                    return "read"
                if sub in ("log", "status", "branch", "rev-parse", "remote"):
                    return "flood"
        if mode == "gate" and prog in ("cat", "sed"):
            return "read"
        if prog == "ls" and any(
            a == "/tmp" or a.startswith("/tmp/") or a.startswith("..") or "R" in a
            for a in argv[1:]
            if a
        ):
            return "flood"
        if mode == "gate" and is_verdict_command(s):
            return "verdict"
        return "standard"
    except (ValueError, TypeError, IndexError, AttributeError):
        return "standard"


def shadow_pressure(
    pct: float | None,
    threshold: float = DEFAULT_PRESSURE_PCT,
    *,
    r_write: float = DEFAULT_R_WRITE,
    r_read: float = DEFAULT_R_READ,
    horizon: int = DEFAULT_HORIZON,
) -> tuple[float, float]:
    """Return ``(factor, shadow_lambda)`` unifying residency economics & window pressure.

    ``factor`` matches :func:`ctx.proxywindow.pressure_factor` when at/above
    ``threshold`` (and is ``1.0`` below). ``shadow_lambda`` is the extra
    per-turn capacity shadow price ``λ`` satisfying::

        base_rate / (base_rate + λ) == factor,   where base_rate = r_write + H * r_read
    """
    factor = pressure_factor(pct, threshold)
    if factor is None:
        return 1.0, 0.0
    base_rate = max(1e-6, float(r_write) + float(horizon) * float(r_read))
    lam = max(0.0, base_rate * (1.0 / factor - 1.0))
    return factor, lam


def _safe_int(value: object, default: int) -> int:
    try:
        if isinstance(value, bool):
            return default
        n = int(value)  # type: ignore[arg-type]
        return n if n > 0 else default
    except (TypeError, ValueError, OverflowError):
        return default


def resolve_gate(
    ws_root: object,
    *,
    base_bytes: int,
    base_lines: int = DEFAULT_INLINE_LINES,
    explicit_cap: bool = False,
    result_tokens: int = DEFAULT_RESULT_TOKENS,
    window_pressure_pct: float = DEFAULT_PRESSURE_PCT,
    cmd_str: str = "",
    tool_name: str = "",
    is_error: bool = False,
    dense: bool = False,
    verdict_coverage_gate: bool = False,
    allow_flood_lowering: bool = False,
    pressure_mode: str = "linear",
    default_bytes: int = DEFAULT_INLINE_BYTES,
) -> GateDecision:
    """Compute the unified inline/emission threshold for a tool call or command."""
    base_b = _safe_int(base_bytes, default_bytes)
    base_l = _safe_int(base_lines, DEFAULT_INLINE_LINES)
    rtok = _safe_int(result_tokens, DEFAULT_RESULT_TOKENS)

    pct: float | None = None
    carriage = 0
    try:
        doc = read_window_doc(ws_root)
        pct = budget_pct(doc)
        if pct is not None and not math.isfinite(pct):
            pct = None
        raw_c = doc.get("turn_carriage_tokens")
        if raw_c is None:
            raw_c = doc.get("last_input_tokens")
        fc = finite_number(raw_c)
        if fc is not None and fc > 0:
            carriage = int(fc)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pct = None
        carriage = 0

    factor, lam = shadow_pressure(pct, window_pressure_pct)
    intent = command_intent(
        cmd_str,
        tool_name=tool_name,
        mode=("legacy" if allow_flood_lowering else "gate"),
    )

    if factor < 1.0:
        if pressure_mode == "step":
            eff_b, eff_l = min(base_b, FLOOD_CAP_BYTES), min(base_l, FLOOD_CAP_LINES)
        else:
            eff_b = (int(base_b * factor) or 1) if base_b > 0 and factor > 0 else 0
            eff_l = (int(base_l * factor) or 1) if base_l > 0 and factor > 0 else 0
        return GateDecision(
            threshold_bytes=eff_b,
            threshold_lines=eff_l,
            intent=intent,
            direction="pressured",
            shadow_lambda=lam,
            budget_pct=pct,
            carriage_tokens=carriage,
            dense=dense,
        )

    if allow_flood_lowering and intent == "flood" and not dense:
        return GateDecision(
            threshold_bytes=min(base_b, FLOOD_CAP_BYTES),
            threshold_lines=min(base_l, FLOOD_CAP_LINES),
            intent=intent,
            direction="explicit" if explicit_cap else "default",
            shadow_lambda=lam,
            budget_pct=pct,
            carriage_tokens=carriage,
            dense=dense,
        )

    tightened = (
        bool(explicit_cap)
        or base_b < default_bytes
        or base_l < DEFAULT_INLINE_LINES
        or rtok < DEFAULT_RESULT_TOKENS
    )
    if tightened:
        return GateDecision(
            threshold_bytes=base_b,
            threshold_lines=base_l,
            intent=intent,
            direction="explicit",
            shadow_lambda=lam,
            budget_pct=pct,
            carriage_tokens=carriage,
            dense=dense,
        )

    if intent == "read":
        return GateDecision(
            threshold_bytes=base_b,
            threshold_lines=base_l,
            intent=intent,
            direction="default",
            shadow_lambda=lam,
            budget_pct=pct,
            carriage_tokens=carriage,
            dense=dense,
        )

    if dense:
        return GateDecision(
            threshold_bytes=max(base_b * 2, RAISE_DENSE_MAX_BYTES),
            threshold_lines=max(base_l * 2, 500),
            intent=intent,
            direction="raised",
            shadow_lambda=lam,
            budget_pct=pct,
            carriage_tokens=carriage,
            dense=dense,
        )

    if intent == "projection":
        eff_b = min(RAISE_PROJECTION_MAX_BYTES, max(24576, base_b, int(carriage * 1.5)))
        return GateDecision(
            threshold_bytes=eff_b,
            threshold_lines=max(base_l, 420),
            intent=intent,
            direction="raised",
            shadow_lambda=lam,
            budget_pct=pct,
            carriage_tokens=carriage,
            dense=dense,
        )

    if is_error and intent != "flood":
        eff_b = max(base_b, RAISE_ERROR_MAX_BYTES)
        return GateDecision(
            threshold_bytes=eff_b,
            threshold_lines=max(base_l, 360),
            intent=intent,
            direction="raised",
            shadow_lambda=lam,
            budget_pct=pct,
            carriage_tokens=carriage,
            dense=dense,
        )

    if carriage > 0 and intent != "flood":
        eff_b = min(RAISE_STANDARD_MAX_BYTES, max(base_b, int(carriage * 0.8)))
        eff_l = max(base_l, 280)
        return GateDecision(
            threshold_bytes=eff_b,
            threshold_lines=eff_l,
            intent=intent,
            direction="raised" if (eff_b > base_b or eff_l > base_l) else "default",
            shadow_lambda=lam,
            budget_pct=pct,
            carriage_tokens=carriage,
            dense=dense,
        )

    vcand = (
        MIN_VERDICT_BYTES
        if (verdict_coverage_gate and intent == "verdict" and not is_error and base_b > MIN_VERDICT_BYTES)
        else 0
    )
    return GateDecision(
        threshold_bytes=base_b,
        threshold_lines=base_l,
        intent=intent,
        direction="default",
        shadow_lambda=lam,
        budget_pct=pct,
        carriage_tokens=carriage,
        dense=dense,
        verdict_candidate_bytes=vcand,
    )


_PARSED_LINES_RE = re.compile(r"parsed:\s*(\d[\d,]*)/(\d[\d,]*)\s+lines")
#: "not listed" with any count but a plain 0 ("10 not listed" is not zero).
_NOT_LISTED_RE = re.compile(r"(?<!\b0 )not listed")
_COVERAGE_RATIO_RE = re.compile(r"coverage=(\d[\d,]*)/(\d[\d,]*)")


def verdict_coverage_complete(digest: str) -> bool:
    """True when a passing verdict digest attests complete coverage with zero omitted items."""
    if not digest or "evidence map omitted" in digest:
        return False
    lines = digest.splitlines()
    first_line = lines[0] if lines else ""
    if "profile=text/v1" in first_line or "profile=capped/v1" in first_line:
        return False
    if not any(
        tag in first_line
        for tag in (
            "profile=pytest/",
            "profile=gotest/",
            "profile=cargotest/",
            "profile=unittest/",
            "profile=jest/",
            "profile=lint/",
            "profile=build/",
        )
    ):
        return False
    if _NOT_LISTED_RE.search(digest):
        return False
    if any(
        m in digest
        for m in (
            "… +",
            "more matches",
            "more failures",
            "output truncated",
            "session may have crashed",
        )
    ):
        return False
    m_cov = _COVERAGE_RATIO_RE.search(digest)
    if m_cov:
        a = int(m_cov.group(1).replace(",", ""))
        b = int(m_cov.group(2).replace(",", ""))
        if a != b:
            return False
    m_parsed = _PARSED_LINES_RE.search(digest)
    if m_parsed:
        p = int(m_parsed.group(1).replace(",", ""))
        tot = int(m_parsed.group(2).replace(",", ""))
        if tot <= 0 or p != tot:
            return False
    elif "omitted:" in digest and "omitted: 0" not in digest:
        return False
    return True


def record_gate_event(
    ws_root: object,
    *,
    tool: str,
    intent: str,
    raw_bytes: int,
    threshold_bytes: int,
    digest_bytes: int | None,
    is_error: bool,
    budget_pct: float | None,
    direction: str,
    coverage_complete: bool | None,
    decision: str,
    ref: str | None = None,
) -> None:
    """Append one bounded telemetry record for non-trivial gate decisions (fail-open)."""
    if not ws_root:
        return
    if int(raw_bytes) < _TELEMETRY_MIN_BYTES and decision == "pass":
        return
    try:
        path = session_reads_dir(str(ws_root), GATE_TELEMETRY_FILENAME)
        parent = os.path.dirname(path)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        row = {
            "schema": GATE_TELEMETRY_SCHEMA,
            "ts": round(time.time(), 3),
            "tool": str(tool),
            "intent": str(intent),
            "raw_bytes": int(raw_bytes),
            "threshold_bytes": int(threshold_bytes),
            "digest_bytes": int(digest_bytes) if digest_bytes is not None else None,
            "is_error": bool(is_error),
            "budget_pct": round(float(budget_pct), 2) if budget_pct is not None else None,
            "direction": str(direction),
            "coverage_complete": coverage_complete,
            "decision": str(decision),
            "ref": str(ref) if ref else None,
        }
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    except (OSError, ValueError, TypeError):
        pass
