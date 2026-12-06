"""Trusted, host-neutral usage records for orchestrated one-shot runs.

The orchestrator must not scrape token-looking numbers from model prose.  This
module accepts only the structured envelopes emitted by supported hosts and
normalises them to the categories used by :mod:`ctx.pricing`.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from ctx import pricing


@dataclass(frozen=True)
class ActualUsage:
    """Measured usage for one host process attempt.

    ``input_tokens`` excludes cached input.  This matters for Codex/OpenAI,
    whose ``input_tokens`` count includes ``cached_input_tokens``; keeping the
    categories disjoint prevents charging cached tokens twice.
    """

    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    cost_basis: str = "priced_tokens"  # ``host_reported`` | ``priced_tokens``
    source: str = ""
    # Model turns the attempt took. The feedback signal the task steward reads:
    # a node burning past its claim is evidence its complexity was
    # underestimated, and that is a policy input, not a limit. 0 when the host
    # did not report it (Antigravity SDK), which the summary keeps distinct
    # from "took zero turns" by counting attempts that reported at all.
    turns: int = 0
    # How ctx priced the tokens, when it did (``cost_basis == "priced_tokens"``
    # from a parsed host envelope). ``price_matched`` is None when ctx did not
    # price this attempt (host-reported cost, injected usage): there is nothing
    # to say about its price row. False means the figure is a guess: the model
    # fell through to the vendor-neutral fallback row, or a versioned id only
    # matched a generic family row. ``pricing_caveat`` names how a long-context
    # rate card was handled on these aggregate counts (estimated from the API
    # request count, or not applied when that count is unknown).
    model: str = ""
    price_matched: bool | None = None
    pricing_caveat: str = ""
    unreported_fields: tuple[str, ...] = ()

    @property
    def partial(self) -> bool:
        return bool(self.unreported_fields)

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
            + self.output_tokens
        )

    def as_dict(self) -> dict[str, Any]:
        out = {
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "cost_basis": self.cost_basis,
            "source": self.source,
            "turns": self.turns,
        }
        if self.price_matched is not None:
            out["model"] = self.model
            out["price_matched"] = self.price_matched
            if self.pricing_caveat:
                out["pricing_caveat"] = self.pricing_caveat
        if self.unreported_fields:
            out["partial"] = True
            out["unreported_fields"] = list(self.unreported_fields)
        return out


#: No real usage count comes near this. A corrupt envelope's count is held
#: to it, so every figure priced from it stays finite and still trips a budget.
_TOKEN_CEILING = 10**15


def _number(value: Any) -> int:
    """A token or turn count from a host envelope. Never raises: ``json``
    accepts ``Infinity``, ``NaN`` and integers too large for a float, and
    ``int(inf)`` or a 400-digit count used to fail the node launch."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if isinstance(value, float):
        if math.isnan(value):
            return 0
        if math.isinf(value):
            return _TOKEN_CEILING if value > 0 else 0
    return max(0, min(int(value), _TOKEN_CEILING))


def _opt_counter(d: dict[str, Any], *keys: str) -> int | None:
    """Return a non-negative integer token counter for the first present non-None
    key in *d*, or ``None`` when none of *keys* was reported. Values that are
    present go through :func:`_number` so corrupt-envelope clamping still runs."""
    for k in keys:
        if k in d and d[k] is not None:
            return _number(d[k])
    return None


def _turns(d: dict[str, Any], *keys: str) -> int:
    """Turn/request metadata default to 0 when omitted (not token usage)."""
    for k in keys:
        if k in d and d[k] is not None:
            return _number(d[k])
    return 0


def _money(value: Any) -> float | None:
    """A host-reported dollar figure, or None when it is not a usable one
    (not a number, NaN, infinite, or too large for a float)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        money = float(value)
    except OverflowError:
        return None
    return max(0.0, money) if math.isfinite(money) else None


def _priced(
    *,
    model: str,
    workspace_root: Path | str | None,
    source: str,
    input_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    output_tokens: int = 0,
    reported_cost: float | None = None,
    turns: int = 0,
    requests: int = 0,
    unreported_fields: tuple[str, ...] = (),
    any_reported_counter: bool = False,
) -> ActualUsage | None:
    """``requests`` is the number of API requests the totals span, when the
    host reports it (0 = unknown). It is not ``turns``: a Codex turn is one
    user turn and spans many requests, so a count of turns would overstate the
    mean prompt per request.

    Guaranteed vs. optional counters by host:
    - Claude JSON: ``input_tokens``, ``output_tokens`` guaranteed;
      ``cache_read_input_tokens``, ``cache_creation_input_tokens``, ``num_turns`` optional.
    - Codex JSONL: ``input_tokens``, ``output_tokens`` guaranteed per
      ``turn.completed`` usage; ``cached_input_tokens``,
      ``cache_write_input_tokens``, ``reasoning_output_tokens`` optional.
    - Antigravity SDK JSON: ``input_tokens``, ``output_tokens`` guaranteed.
    When a guaranteed counter is omitted/None and the host did not report a
    dollar figure, ``cost_usd`` remains ``None`` and ``unreported_fields``
    records the missing counter names instead of pricing missing tokens as zero.
    """
    tokens = {
        "input": max(0, input_tokens),
        "cache_read": max(0, cache_read_tokens),
        "cache_write": max(0, cache_write_tokens),
        "output": max(0, output_tokens),
    }
    if (
        not any(tokens.values())
        and reported_cost is None
        and not (unreported_fields and any_reported_counter)
    ):
        return None
    if reported_cost is not None:
        return ActualUsage(
            input_tokens=tokens["input"],
            cache_read_tokens=tokens["cache_read"],
            cache_write_tokens=tokens["cache_write"],
            output_tokens=tokens["output"],
            cost_usd=reported_cost,
            cost_basis="host_reported",
            source=source,
            turns=max(0, int(turns)),
            unreported_fields=unreported_fields,
        )
    if unreported_fields:
        missing = ", ".join(unreported_fields)
        return ActualUsage(
            input_tokens=tokens["input"],
            cache_read_tokens=tokens["cache_read"],
            cache_write_tokens=tokens["cache_write"],
            output_tokens=tokens["output"],
            cost_usd=None,
            cost_basis="partial_unpriced",
            source=source,
            turns=max(0, int(turns)),
            model=model or "",
            pricing_caveat=f"partial usage: unreported {missing}",
            unreported_fields=unreported_fields,
        )
    # These are session totals, not per-request usage, so a model's long-context
    # rate card can only be estimated, from the API request count, assuming
    # the prompts grew evenly; the caveat on the record says so and bounds the
    # error (base rates, and how low they can be, when the count is unknown).
    table = pricing.load_table(workspace_root)
    price, matched = pricing.price_match(model, table=table)
    cost, caveat = price.cost_usd_aggregate(
        input_tokens=tokens["input"],
        cache_read_tokens=tokens["cache_read"],
        cache_write_tokens=tokens["cache_write"],
        output_tokens=tokens["output"],
        requests=max(0, int(requests)),
    )
    return ActualUsage(
        input_tokens=tokens["input"],
        cache_read_tokens=tokens["cache_read"],
        cache_write_tokens=tokens["cache_write"],
        output_tokens=tokens["output"],
        cost_usd=cost,
        cost_basis="priced_tokens",
        source=source,
        turns=max(0, int(turns)),
        model=model or "",
        price_matched=matched,
        pricing_caveat=caveat,
    )


def _last_result_event(stdout: str) -> dict | None:
    """The final ``type: result`` line of a stream-json transcript, or None."""
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            return event
    return None


def parse_claude_json(
    stdout: str,
    *,
    model: str,
    workspace_root: Path | str | None = None,
) -> tuple[str, ActualUsage | None]:
    """Extract Claude Code's ``--output-format json`` result and usage.

    ``--output-format stream-json`` (used when the orchestrator's idle
    beacon is on) ends with the same result document as its last event,
    ``{"type": "result", ...}``; the events before it are the beacon and
    carry nothing this parser needs, so the last result line is the doc.
    """
    try:
        doc = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        doc = _last_result_event(stdout)
        if doc is None:
            return stdout, None
    if not isinstance(doc, dict):
        return stdout, None
    raw_usage = doc.get("usage")
    usage = raw_usage if isinstance(raw_usage, dict) else {}
    inp = _opt_counter(usage, "input_tokens")
    out = _opt_counter(usage, "output_tokens")
    unreported = tuple(
        name for name, val in (("input_tokens", inp), ("output_tokens", out))
        if val is None
    )
    n_turns = _turns(doc, "num_turns")
    measured = _priced(
        model=model,
        workspace_root=workspace_root,
        source="claude_json",
        input_tokens=0 if inp is None else inp,
        cache_read_tokens=_turns(usage, "cache_read_input_tokens"),
        cache_write_tokens=_turns(usage, "cache_creation_input_tokens"),
        output_tokens=0 if out is None else out,
        reported_cost=_money(doc.get("total_cost_usd")),
        turns=n_turns,
        # Claude Code's num_turns counts the agent loop's model turns, about
        # one API request each, so it stands in for the request count.
        requests=n_turns,
        unreported_fields=unreported,
        any_reported_counter=(inp is not None or out is not None),
    )
    result = doc.get("result")
    if not isinstance(result, str):
        structured = doc.get("structured_output")
        result = json.dumps(structured, sort_keys=True) if structured is not None else stdout
    return result, measured


def parse_codex_jsonl(
    stdout: str,
    *,
    model: str,
    workspace_root: Path | str | None = None,
) -> tuple[str, ActualUsage | None]:
    """Extract Codex ``exec --json`` agent text and turn usage.

    Codex reports cached input as a subset of input, unlike Anthropic's
    disjoint counters, so the uncached category is reduced before pricing.
    """
    messages: list[str] = []
    totals = {"input": 0, "cache_read": 0, "cache_write": 0, "output": 0}
    saw_usage = False
    saw_counter = False
    unreported_set: set[str] = set()
    parsed_any = False
    turns = 0
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        parsed_any = True
        item = event.get("item")
        if (
            event.get("type") == "item.completed"
            and isinstance(item, dict)
            and item.get("type") == "agent_message"
            and isinstance(item.get("text"), str)
        ):
            messages.append(item["text"])
        raw = event.get("usage")
        if event.get("type") == "turn.completed":
            turns += 1
        if event.get("type") == "turn.completed" and isinstance(raw, dict):
            inp = _opt_counter(raw, "input_tokens")
            out = _opt_counter(raw, "output_tokens")
            if inp is None:
                unreported_set.add("input_tokens")
            else:
                saw_counter = True
            if out is None:
                unreported_set.add("output_tokens")
            else:
                saw_counter = True
            full_input = 0 if inp is None else inp
            cached = _turns(raw, "cached_input_tokens")
            totals["input"] += max(0, full_input - cached)
            totals["cache_read"] += cached
            totals["cache_write"] += _turns(raw, "cache_write_input_tokens")
            totals["output"] += (0 if out is None else out) + _turns(
                raw, "reasoning_output_tokens"
            )
            saw_usage = True
    if not parsed_any:
        return stdout, None
    measured = None
    if saw_usage:
        measured = _priced(
            model=model,
            workspace_root=workspace_root,
            source="codex_jsonl",
            input_tokens=totals["input"],
            cache_read_tokens=totals["cache_read"],
            cache_write_tokens=totals["cache_write"],
            output_tokens=totals["output"],
            turns=turns,
            # No request count: each turn.completed closes a user turn of
            # many API requests, and Codex reports no per-request count.
            unreported_fields=tuple(sorted(unreported_set)),
            any_reported_counter=saw_counter,
        )
    return (messages[-1] if messages else stdout), measured


def parse_antigravity_sdk_json(
    stdout: str,
    *,
    model: str,
    workspace_root: Path | str | None = None,
) -> tuple[str, ActualUsage | None]:
    """Extract the final usage record emitted by ctx's SDK shim ``--json``."""
    lines = stdout.splitlines()
    if not lines:
        return stdout, None
    try:
        doc = json.loads(lines[-1])
    except (json.JSONDecodeError, TypeError):
        return stdout, None
    if not isinstance(doc, dict):
        return stdout, None
    inp = _opt_counter(doc, "input_tokens")
    out = _opt_counter(doc, "output_tokens")
    unreported = tuple(
        name for name, val in (("input_tokens", inp), ("output_tokens", out))
        if val is None
    )
    measured = _priced(
        model=model,
        workspace_root=workspace_root,
        source="antigravity_sdk_json",
        input_tokens=0 if inp is None else inp,
        output_tokens=0 if out is None else out,
        unreported_fields=unreported,
        any_reported_counter=(inp is not None or out is not None),
    )
    return "\n".join(lines[:-1]), measured


def parse_host_output(
    host: str,
    stdout: str,
    *,
    model: str,
    workspace_root: Path | str | None = None,
) -> tuple[str, ActualUsage | None]:
    """Dispatch a known structured host envelope; never parse plain prose."""
    if host == "claude":
        return parse_claude_json(stdout, model=model, workspace_root=workspace_root)
    if host == "codex":
        return parse_codex_jsonl(stdout, model=model, workspace_root=workspace_root)
    if host == "antigravity-sdk":
        return parse_antigravity_sdk_json(
            stdout, model=model, workspace_root=workspace_root
        )
    return stdout, None


def coerce_usage(value: Any) -> ActualUsage | None:
    """Accept typed usage or a small canonical mapping from injected launchers."""
    if isinstance(value, ActualUsage):
        return value
    if not isinstance(value, dict):
        return None
    try:
        inp = _opt_counter(value, "input_tokens")
        out = _opt_counter(value, "output_tokens")
        raw_unrep = value.get("unreported_fields")
        unrep_set = {str(f) for f in raw_unrep} if isinstance(raw_unrep, (list, tuple)) else set()
        if inp is None:
            unrep_set.add("input_tokens")
        if out is None:
            unrep_set.add("output_tokens")
        unreported = tuple(
            f for f in ("input_tokens", "output_tokens") if f in unrep_set
        ) + tuple(sorted(unrep_set - {"input_tokens", "output_tokens"}))
        cost = _money(value.get("cost_usd"))
        basis = str(value.get("cost_basis") or "priced_tokens")
        caveat = str(value.get("pricing_caveat") or "")
        if cost is None and unreported:
            basis = "partial_unpriced"
            if not caveat:
                caveat = f"partial usage: unreported {', '.join(unreported)}"
        usage = ActualUsage(
            input_tokens=0 if inp is None else inp,
            cache_read_tokens=_turns(value, "cache_read_tokens"),
            cache_write_tokens=_turns(value, "cache_write_tokens"),
            output_tokens=0 if out is None else out,
            cost_usd=cost,
            cost_basis=basis,
            source=str(value.get("source") or "injected"),
            turns=_turns(value, "turns"),
            pricing_caveat=caveat,
            unreported_fields=unreported,
        )
    except Exception:
        return None
    if usage.total_tokens or usage.cost_usd is not None or (
        usage.unreported_fields and (inp is not None or out is not None)
    ):
        return usage
    return None


def summarize_usage(attempts: Iterable[ActualUsage | None]) -> dict[str, Any]:
    """Aggregate attempts without turning missing observations into zero use."""
    rows = list(attempts)
    measured = [row for row in rows if row is not None]
    partial_rows = any(row.partial for row in measured)
    status = (
        "available"
        if rows and len(measured) == len(rows) and not partial_rows
        else "partial"
        if measured
        else "unavailable"
    )
    costs = [row.cost_usd for row in measured if row.cost_usd is not None]
    bases = sorted({row.cost_basis for row in measured})
    out = {
        "status": status,
        "attempts_total": len(rows),
        "attempts_measured": len(measured),
        "input_tokens": sum(row.input_tokens for row in measured),
        "cache_read_tokens": sum(row.cache_read_tokens for row in measured),
        "cache_write_tokens": sum(row.cache_write_tokens for row in measured),
        "output_tokens": sum(row.output_tokens for row in measured),
        "total_tokens": sum(row.total_tokens for row in measured),
        "cost_usd": sum(costs) if costs else None,
        "cost_complete": bool(measured) and len(costs) == len(rows),
        "cost_basis": bases[0] if len(bases) == 1 else "mixed" if bases else None,
        "sources": sorted({row.source for row in measured if row.source}),
        "turns": sum(row.turns for row in measured),
        # How many measured attempts reported a turn count at all, so a 0
        # above can be read as "unreported" rather than "instant".
        "turns_reported": sum(1 for row in measured if row.turns > 0),
    }
    unreported = sorted({f for row in measured for f in row.unreported_fields})
    if unreported:
        out["unreported_fields"] = unreported
    # Pricing provenance, present only when ctx itself priced at least one
    # attempt from token counts (host-reported or injected costs have no price
    # row to describe). Sorted, so the document is deterministic.
    priced = [row for row in measured if row.price_matched is not None]
    if priced:
        out["unpriced_models"] = sorted(
            {row.model or "unknown" for row in priced if row.price_matched is False}
        )
        out["pricing_caveats"] = sorted({row.pricing_caveat for row in priced if row.pricing_caveat})
    return out


__all__ = [
    "ActualUsage",
    "coerce_usage",
    "parse_antigravity_sdk_json",
    "parse_claude_json",
    "parse_codex_jsonl",
    "parse_host_output",
    "summarize_usage",
]
