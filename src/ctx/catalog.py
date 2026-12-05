"""Routing dimensions beyond price: specialities, latency, throughput, benchmarks.

:mod:`ctx.hosts` says which models a harness can run and what capability tier
each sits in. :mod:`ctx.pricing` says what they cost. This module carries the
*other* signals a coordinator may weigh when two candidates clear the same
capability bar — what a model is actually good at, how fast it feels, how much
it emits per second, and what a benchmark claims — so routing is not reduced to
"cheapest thing above the tier line".

The load-bearing rule is provenance. Every quantitative claim in
``data/model-catalog.json`` carries a ``source``, and :func:`lint_catalog`
rejects one that does not. A routing decision made on an invented benchmark is
worse than one made on price alone, because it *looks* informed — and this
project's own charter is receipts before doctrine.

Absent data means unknown, never bad. :func:`speciality_score` returns a
neutral score for a model with no catalog row, so a newly added model is never
silently deprioritised for lacking measurements nobody has taken yet.

Overridable per repo with a ``.ctx-catalog.json`` at the workspace root, in the
same spirit as ``.ctx-prices.json``.

A row may also carry a ``context_window`` ({tokens, tokens_1m, source}); see
:func:`context_window_for`. Those rows sit after the general rows so the
speciality lookups keep resolving to the general row first.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

CATALOG_FILENAME = ".ctx-catalog.json"
LATENCY_CLASSES = ("fast", "moderate", "deliberate")
# Unknown latency sorts as `moderate`, not `fast`: the costly error is assuming
# a deliberate model is snappy and building a latency-sensitive route on it.
DEFAULT_LATENCY = "moderate"


def _builtin_path() -> Path:
    return Path(__file__).resolve().parent / "data" / "model-catalog.json"


def load_catalog(workspace_root: Path | str | None = None) -> dict[str, Any]:
    """The shipped catalog, overlaid by a workspace ``.ctx-catalog.json``.

    Fail-open like every other data read in this package: an unreadable or
    malformed override is ignored rather than raised, because a broken catalog
    must degrade routing to price-and-tier, not break the run.
    """
    try:
        table = json.loads(_builtin_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": "ctx.model-catalog/v1", "models": []}
    if workspace_root:
        override = Path(workspace_root) / CATALOG_FILENAME
        try:
            doc = json.loads(override.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("models"), list):
                # Overrides are merged per `match`, so a repo can adjust one
                # model without restating the whole table.
                by_match = {str(m.get("match", "")): dict(m)
                            for m in table.get("models", [])}
                shipped_keys = list(by_match.keys())
                new_keys: list[str] = []
                for row in doc["models"]:
                    key = str(row.get("match", ""))
                    if key:
                        if key not in by_match:
                            new_keys.append(key)
                        by_match.setdefault(key, {}).update(row)
                # new override matches go first: appending them kept a new specific
                # match after the shipped general row, so it could never win first-match
                table = {**table, **{k: v for k, v in doc.items() if k != "models"},
                         "models": [by_match[k] for k in new_keys]
                                   + [by_match[k] for k in shipped_keys]}
        except (OSError, ValueError):
            pass
    return table


def _token_matches(match: str, model: str) -> bool:
    """Same letter-boundary rule as ctx.pricing: `claude-opus` matches
    `claude-opus-4.8` but not `claude-opusx`."""
    m, low = (match or "").lower(), (model or "").lower()
    if not m or not low or m not in low:
        return False
    i = low.index(m)
    before_ok = i == 0 or not low[i - 1].isalnum()
    j = i + len(m)
    after_ok = j == len(low) or not low[j].isalnum()
    return before_ok and after_ok


def entry_for(model: str, *, table: dict[str, Any] | None = None,
              workspace_root: Path | str | None = None) -> dict[str, Any]:
    """The catalog row for a model id, or ``{}`` when nothing matches.

    Entries are ordered specific->general and the first match wins, mirroring
    the price table so the two never disagree about which row applies.
    """
    tbl = table if table is not None else load_catalog(workspace_root)
    for row in tbl.get("models") or []:
        if _token_matches(str(row.get("match", "")), model):
            return row
    return {}


_DEFAULT_CONTEXT_WINDOW = 200_000
_PROVIDER_PREFIX = re.compile(r"^.*/")
_DATE_SUFFIX = re.compile(r"-\d{8}$")
_DOTTED_VERSION = re.compile(r"(?<=\d)\.(?=\d)")


def _window_key(model_id: str) -> tuple[str, bool]:
    """Normalised id for window lookup, plus whether it carried a ``[1m]`` marker.

    Strips a gateway prefix (``anthropic/``), the ``[1m]`` marker and a dated
    ``-YYYYMMDD`` suffix, and spells versions with hyphens, so every form a
    proxy or host may report resolves to the same row."""
    low = _PROVIDER_PREFIX.sub("", (model_id or "").lower().strip())
    marked = low.endswith("[1m]")
    if marked:
        low = low[: -len("[1m]")]
    return _DATE_SUFFIX.sub("", _DOTTED_VERSION.sub("-", low)), marked


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def context_window_for(
    model_id: str, workspace_root: Path | str | None = None, *,
    long_context: bool = False, table: dict[str, Any] | None = None,
) -> tuple[int, bool]:
    """``(limit, known)``: the context window a model id runs with.

    ``known`` is False when no catalog row carries a ``context_window`` for the
    model, or the matching row is malformed; the limit is then the 200k default
    so a caller still has a number, but can say it is assumed. A row's larger
    ``tokens_1m`` window applies when the id carries a ``[1m]`` marker or the
    caller passes ``long_context`` (the context-1m beta header), and only if the
    row declares one. Never raises."""
    try:
        key, marked = _window_key(model_id)
        if not key:
            return _DEFAULT_CONTEXT_WINDOW, False
        tbl = table if table is not None else load_catalog(workspace_root)
        for row in tbl.get("models") or []:
            if "context_window" not in row:
                continue
            match, _ = _window_key(str(row.get("match", "")))
            if not _token_matches(match, key):
                continue
            cw = row["context_window"]
            if not isinstance(cw, dict) or not _positive_int(cw.get("tokens")):
                return _DEFAULT_CONTEXT_WINDOW, False
            big = cw.get("tokens_1m")
            if (marked or long_context) and _positive_int(big):
                return big, True
            return cw["tokens"], True
    except Exception:
        pass
    return _DEFAULT_CONTEXT_WINDOW, False


def specialities(model: str, **kw) -> tuple[str, ...]:
    return tuple(entry_for(model, **kw).get("specialities") or ())


def anti_specialities(model: str, **kw) -> tuple[str, ...]:
    """Work this model is declared to be a poor fit for. Advisory: it never
    blocks a route, it only breaks ties away from a known-bad match."""
    return tuple(entry_for(model, **kw).get("anti_specialities") or ())


def latency_class(model: str, **kw) -> str:
    got = str(entry_for(model, **kw).get("latency_class") or "")
    return got if got in LATENCY_CLASSES else DEFAULT_LATENCY


def throughput(model: str, **kw) -> float | None:
    """Measured output tokens/second, or None when nobody has measured it.

    None is not zero and not slow — callers must treat it as unknown.
    """
    row = entry_for(model, **kw).get("throughput_output_tok_s") or {}
    val = row.get("median")
    return float(val) if isinstance(val, (int, float)) else None


def benchmark(model: str, suite: str, **kw) -> dict[str, Any] | None:
    """A sourced benchmark score, or None. Never returns an unsourced score:
    :func:`lint_catalog` keeps them out of the table in the first place."""
    got = (entry_for(model, **kw).get("benchmarks") or {}).get(suite)
    return got if isinstance(got, dict) and got.get("source") else None


def speciality_score(model: str, need_tags: tuple[str, ...], **kw) -> int:
    """How well a model's declared specialities cover the requested work.

    Positive per covered tag, negative per anti-speciality hit. A model with no
    catalog row scores 0 — neutral, because unknown is not bad. Advisory only:
    the router still gates on capability tier and breaks ties on price.
    """
    if not need_tags:
        return 0
    spec = set(specialities(model, **kw))
    anti = set(anti_specialities(model, **kw))
    want = set(need_tags)
    return len(want & spec) - 2 * len(want & anti)


def lint_catalog(table: dict[str, Any] | None = None) -> list[str]:
    """Provenance check: every quantitative claim must name a source.

    Returns a list of human-readable problems (empty when clean) rather than
    raising, so it can be used both as a test assertion and as a `ctx doctor`
    line without two code paths.
    """
    tbl = table if table is not None else load_catalog()
    problems: list[str] = []
    for row in tbl.get("models") or []:
        name = str(row.get("match", "?"))
        if row.get("latency_class") and not row.get("latency_source"):
            problems.append(f"{name}: latency_class without latency_source")
        if row.get("latency_class") and row["latency_class"] not in LATENCY_CLASSES:
            problems.append(f"{name}: unknown latency_class {row['latency_class']!r}")
        tp = row.get("throughput_output_tok_s")
        if isinstance(tp, dict):
            if not tp.get("source"):
                problems.append(f"{name}: throughput without a source")
            if not isinstance(tp.get("median"), (int, float)):
                problems.append(f"{name}: throughput without a numeric median")
        for suite, got in (row.get("benchmarks") or {}).items():
            if not isinstance(got, dict) or not got.get("source"):
                problems.append(f"{name}: benchmark {suite!r} without a source")
            elif not isinstance(got.get("score"), (int, float)):
                problems.append(f"{name}: benchmark {suite!r} without a numeric score")
        cw = row.get("context_window")
        if cw is not None:
            if not isinstance(cw, dict):
                problems.append(f"{name}: context_window is not an object")
            else:
                if not cw.get("source"):
                    problems.append(f"{name}: context_window without a source")
                if not _positive_int(cw.get("tokens")):
                    problems.append(f"{name}: context_window without a positive integer tokens")
                if cw.get("tokens_1m") is not None and not _positive_int(cw["tokens_1m"]):
                    problems.append(f"{name}: context_window tokens_1m is not a positive integer")
        for key in ("observed_behaviour", "observed_cost_risk"):
            got = row.get(key)
            if isinstance(got, dict) and not got.get("source"):
                problems.append(f"{name}: {key} without a source")
    return problems
