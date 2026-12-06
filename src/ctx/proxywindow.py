"""One fail-open reader for the Tier-0 proxy's ``window.json`` (R3).

The observer proxy writes ground truth about the session — context-window
fullness, model id, context limit, cumulative output tokens, request count,
contained bytes — to ``<workspace>/.ctx-session-reads/proxy/window.json``.
Five planes read it: the guard's window-pressure loop, the guard's price
note, the emission governor, the delivery-policy resolver, the engagement
model profile, and the status line.

Each carried its own ``open`` + ``json.load`` + bare ``except`` — six
copies of the same fail-open contract, differing only in which key they
pulled out afterwards.

**The contract, which every caller depends on and none may change:** the
file is written by a process the harness does not control and is *routinely
absent* — a plain ``ctx`` session with no proxy never creates it. Absence is
normal, not an error. So is a half-written file: the proxy writes atomically
(temp + rename), but a reader on another host, a truncated write, or a
hand-edited file must all degrade the same way. Every failure — missing
workspace root, missing file, IO error, malformed JSON, or a document that
is not a JSON object — yields the empty document. Nothing here raises, and
no pressure, nudge, or price is ever applied because telemetry broke.

Deliberately its own module rather than a function in :mod:`ctx.hook`: the
hook is the safety plane, and :mod:`ctx.resolver` must not create an import
edge into it (see that module's header). Both now depend on this instead.

Hot path: :mod:`ctx.hook` imports this on every intercepted tool call, so
module scope is ``json`` + ``os`` (via :mod:`ctx.sessiondir`) only — both
already loaded by the hook itself.
"""

from __future__ import annotations

import json
import os

from ctx.sessiondir import session_reads_dir

__all__ = [
    "DEFAULT_WORKING_BUDGET_TOKENS",
    "PROXY_SUBDIR",
    "WINDOW_FILENAME",
    "WORKING_BUDGET_ENV",
    "budget_pct",
    "read_window_doc",
    "window_path",
    "working_budget_cap",
    "working_budget_tokens",
]

#: The proxy's state directory, inside the house ledger directory. Named here
#: because both ends of the contract need it: ``ctx wrap`` creates it and the
#: readers below look in it.
PROXY_SUBDIR = "proxy"
#: The snapshot file itself — :mod:`ctx.proxy` writes it (atomically, via a
#: sibling ``.tmp``), everything else only ever reads it.
WINDOW_FILENAME = "window.json"

#: The working budget: how many prompt tokens ctx treats as "full" when it
#: decides how hard to trim output (guard budgets, ``ctx run``'s inline cap,
#: ``ctx get``'s result budget, digest engagement, opt-in rescue). It is
#: ``min(context window, this)``, so a 200K-window model is unaffected and a
#: 1M-window model is trimmed from the same token counts as before 1.3.0 read
#: its real window. Warnings about the window itself (status line, checkpoint
#: advice) still use the real ``window_pct``.
DEFAULT_WORKING_BUDGET_TOKENS = 200_000
#: Override: a positive token count, or ``window`` to trim against the full
#: context window (1.3.0's behaviour on 1M models).
WORKING_BUDGET_ENV = "CTX_WORKING_BUDGET_TOKENS"


def working_budget_cap() -> int | None:
    """The configured cap in tokens: ``CTX_WORKING_BUDGET_TOKENS`` or 200,000.
    None when the override is ``window`` (or ``0``): trim against the full
    context window. A malformed override is ignored."""
    raw = os.environ.get(WORKING_BUDGET_ENV, "").strip().lower()
    if raw in ("window", "0"):
        return None
    if raw:
        try:
            val = int(raw.replace("_", "").replace(",", ""))
        except ValueError:
            val = 0
        if val > 0:
            return val
    return DEFAULT_WORKING_BUDGET_TOKENS


def working_budget_tokens(context_limit) -> int:
    """``min(context_limit, working_budget_cap())``. Never raises; a
    non-positive or non-numeric ``context_limit`` yields the cap (or the
    200,000 default when the cap is the window itself)."""
    cap = working_budget_cap()
    try:
        limit = 0 if isinstance(context_limit, bool) else int(context_limit)
    except (TypeError, ValueError, OverflowError):
        limit = 0
    if limit <= 0:
        return DEFAULT_WORKING_BUDGET_TOKENS if cap is None else cap
    return limit if cap is None else min(limit, cap)


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if val == val and val not in (float("inf"), float("-inf")) else None


def budget_pct(doc) -> float | None:
    """How full the working budget is, in percent: the number every output
    trimming rule compares with ``window_pressure_pct``.

    Prefers the proxy's own ``budget_pct``. A document without it (an older
    proxy, an external gateway via ``CTX_WINDOW_FILE``) is recomputed from its
    token count and ``context_limit`` when both are present, and otherwise
    falls back to ``window_pct``. None when the document carries no usable
    number, so no pressure is applied because telemetry is missing."""
    if not isinstance(doc, dict):
        return None
    own = _finite_number(doc.get("budget_pct"))
    if own is not None:
        return own
    tokens = _finite_number(doc.get("context_tokens"))
    if tokens is None:
        tokens = _finite_number(doc.get("last_input_tokens"))
    limit = _finite_number(doc.get("context_limit"))
    if tokens is not None and tokens > 0 and limit is not None and limit > 0:
        return round(100 * tokens / working_budget_tokens(int(limit)), 1)
    return _finite_number(doc.get("window_pct"))


def window_path(workspace_root) -> str:
    """Where the proxy (or an external gateway via ``CTX_WINDOW_FILE``) writes
    its snapshot. Absolute, str."""
    override = os.environ.get("CTX_WINDOW_FILE", "").strip()
    if override:
        return override
    return session_reads_dir(workspace_root, PROXY_SUBDIR, WINDOW_FILENAME)


def _reject_nonfinite(token: str) -> None:
    """Reject non-standard JSON ``NaN`` / ``Infinity`` constants so window
    telemetry stays strictly finite and fails open to ``{}``."""
    raise ValueError(f"non-finite JSON constant: {token}")


def read_window_doc(workspace_root) -> dict:
    """The proxy's window document, or ``{}``.

    Checks ``CTX_WINDOW_FILE`` first when set and readable (letting an external
    gateway such as Branchyard/AIPlex push live multi-wire window pressure into
    Straitjacket with zero extra proxy hop), then falls back to
    ``<workspace>/.ctx-session-reads/proxy/window.json``. Fail-open by contract:
    missing, unreadable, or corrupt JSON (including non-finite NaN/Infinity
    constants) always yields ``{}``. Callers pull their own keys out of the
    returned mapping and are responsible for their own type checks on the values.
    """
    override = os.environ.get("CTX_WINDOW_FILE", "").strip()
    if override:
        try:
            with open(override, "r", encoding="utf-8") as fh:
                doc = json.load(fh, parse_constant=_reject_nonfinite)
            if isinstance(doc, dict):
                return doc
        except Exception:
            pass
    if not workspace_root:
        return {}
    try:
        with open(
            session_reads_dir(workspace_root, PROXY_SUBDIR, WINDOW_FILENAME),
            "r",
            encoding="utf-8",
        ) as fh:
            doc = json.load(fh, parse_constant=_reject_nonfinite)
    except Exception:
        return {}
    return doc if isinstance(doc, dict) else {}
