"""JSON and JSON Lines digest profiles: schema shape without payload bytes."""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from ctx.digest.base import DigestContext, Profile
from ctx.textutil import clip_redacting, fmt_int, loads_fast, one_line, redact_before_transform


HEAD_RECORDS = 5  # records inlined verbatim before a span to the rest
HEAD_WIDTH = 200  # per-record character cap
_TABLE_ROWS = 8
_TABLE_COLS = 6
_SAMPLE_LIMIT = 500
_FULL_COUNT_LIMIT = 50_000

_NOISE_COL_RE = re.compile(
    r"(?:^(?:url|href|self|links|_links|etag|node_id|gravatar_id|body_html|sha256|checksum|signature)$|_url$|_html$)",
    re.I,
)
_STATUS_COL_NAMES = frozenset({
    "status", "state", "level", "severity", "result", "outcome",
    "conclusion", "ok", "passed", "failed", "error", "exit_code", "code",
})
_ANOMALY_VAL_RE = re.compile(
    r"\b(?:error|fail|failed|failure|critical|fatal|false|crash|timeout|timed_out|denied|rejected|5\d\d|4\d\d)\b",
    re.I,
)
_HEX_OR_B64_RE = re.compile(r"^(?:sha256:)?(?:[0-9a-f]{24,}|[A-Za-z0-9+/=_-]{24,}==?)$")
_PRIORITY_ID_COLS = frozenset({"id", "name", "title", "job", "service", "path", "file", "key", "kind", "user"})
_MSG_COLS = frozenset({"message", "msg", "reason", "detail", "summary"})


def _is_scalar(v: Any) -> bool:
    return v is None or isinstance(v, (str, int, float, bool))


def _cell_str(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return one_line(v)
    if isinstance(v, list):
        return f"[{len(v)}]"
    if isinstance(v, dict):
        return f"{{{len(v)}}}"
    return one_line(str(v))


def _row_is_anomalous(rec: dict[str, Any]) -> bool:
    for k, v in rec.items():
        lk = str(k).lower()
        if lk in ("ok", "passed") and v is False:
            return True
        if lk == "failed" and v is True:
            return True
        if lk in ("error", "err", "exception") and v not in (None, "", False, 0):
            return True
        if lk in _STATUS_COL_NAMES and isinstance(v, str) and _ANOMALY_VAL_RE.search(v):
            return True
    return False


def _should_render_table(arr: list[Any], ctx: DigestContext) -> bool:
    if len(arr) < 3:
        return False
    head_n = min(len(arr), 20)
    if not all(isinstance(r, dict) for r in arr[:head_n]):
        return False
    if getattr(ctx, "focus_terms", ()):
        return True
    sample = [r for r in arr[: min(len(arr), 50)] if isinstance(r, dict)]
    if not sample:
        return False
    all_keys: list[str] = []
    seen_k: set[str] = set()
    has_noise_key_or_url = False
    has_anomaly = False
    for r in sample:
        if _row_is_anomalous(r):
            has_anomaly = True
        for k, v in r.items():
            sk = str(k)
            if sk not in seen_k:
                seen_k.add(sk)
                all_keys.append(sk)
                if _NOISE_COL_RE.search(sk):
                    has_noise_key_or_url = True
            if isinstance(v, str) and (v.startswith("http://") or v.startswith("https://")):
                has_noise_key_or_url = True
    if len(all_keys) >= 5 or has_noise_key_or_url or has_anomaly:
        return True
    if len(all_keys) >= 4:
        for k in all_keys:
            vals = [r.get(k) for r in sample if k in r]
            if len(vals) == len(sample) and all(_is_scalar(v) for v in vals):
                rendered_vals = {_cell_str(v) for v in vals}
                if len(rendered_vals) == 1 and len(next(iter(rendered_vals))) <= 80:
                    return True
    return False


def _score_record(idx: int, rec: dict[str, Any], focus_terms: tuple[str, ...]) -> float:
    score = 0.0
    if _row_is_anomalous(rec):
        score += 4.0
    for k, v in rec.items():
        lk = str(k).lower()
        if lk in _MSG_COLS and isinstance(v, str) and _ANOMALY_VAL_RE.search(v):
            score += 1.5
    if focus_terms:
        parts = []
        for k, v in rec.items():
            if _is_scalar(v):
                parts.append(f"{k} {_cell_str(v)}")
        hay = " ".join(parts).lower()
        score += sum(2.5 for t in focus_terms if t in hay)
    return score


def _render_tabular_records(
    arr: list[dict[str, Any]],
    ptr_prefix: str | None,
    rid: str,
    ctx: DigestContext,
    *,
    line_numbers: list[int] | None = None,
    complete_parse: bool = True,
) -> list[str]:
    focus_terms = tuple(getattr(ctx, "focus_terms", ()) or ())
    all_dict_rows = [r for r in arr if isinstance(r, dict)]
    if not all_dict_rows:
        return []
    schema_rows = all_dict_rows[:_SAMPLE_LIMIT]
    exact_counts = bool(complete_parse and len(all_dict_rows) <= _FULL_COUNT_LIMIT)
    count_rows = all_dict_rows if len(all_dict_rows) <= _FULL_COUNT_LIMIT else schema_rows

    ordered_cols: list[str] = []
    seen_c: set[str] = set()
    for r in schema_rows:
        for k in r.keys():
            sk = str(k)
            if sk not in seen_c:
                seen_c.add(sk)
                ordered_cols.append(sk)

    constants: list[str] = []
    const_set: set[str] = set()
    omitted_noise: list[str] = []
    noise_set: set[str] = set()
    distributions: list[str] = []
    varying_cols: list[str] = []

    focus_col_set = set(focus_terms)

    for col in ordered_cols:
        lcol = col.lower()
        col_focused = (lcol in focus_col_set) or any(t in lcol for t in focus_terms)
        present_vals = [r[col] for r in count_rows if col in r]
        scalar_vals = [v for v in present_vals if _is_scalar(v)]

        # Constant short scalar hoisting across all counted rows.
        if (
            len(present_vals) == len(count_rows)
            and len(scalar_vals) == len(count_rows)
            and len({_cell_str(v) for v in scalar_vals}) == 1
        ):
            sval = _cell_str(scalar_vals[0])
            if len(sval) <= 80:
                const_set.add(col)
                constants.append(f"{one_line(col)}={clip_redacting(sval, 48)}")
                continue

        # Noise / URL / opaque hash column demotion unless explicitly focused.
        if not col_focused:
            if _NOISE_COL_RE.search(col):
                noise_set.add(col)
                omitted_noise.append(one_line(col))
                continue
            schema_present = [r[col] for r in schema_rows if col in r]
            str_vals = [v for v in schema_present if isinstance(v, str) and v]
            if str_vals:
                noisy_cnt = sum(
                    1 for sv in str_vals
                    if sv.startswith(("http://", "https://")) or _HEX_OR_B64_RE.match(sv)
                )
                if noisy_cnt * 10 >= len(str_vals) * 7:
                    noise_set.add(col)
                    omitted_noise.append(one_line(col))
                    continue

        varying_cols.append(col)

        # Categorical distributions on status or low-cardinality string/bool columns.
        if scalar_vals and (
            lcol in _STATUS_COL_NAMES
            or all(v is None or isinstance(v, (str, bool)) for v in scalar_vals)
        ):
            raw_counts = Counter(_cell_str(v) for v in scalar_vals)
            if len(raw_counts) <= 16:
                counts: Counter[str] = Counter()
                for raw_k, cnt in raw_counts.items():
                    counts[redact_before_transform(raw_k)] += cnt
                if 2 <= len(counts) <= 8:
                    dist_str = ", ".join(
                        f"{clip_redacting(k, 24)}:{v}" for k, v in counts.most_common(6)
                    )
                    distributions.append(f"{one_line(col)}={{{dist_str}}}")

    def _col_rank(col: str, orig_pos: int) -> tuple[float, int]:
        lc = col.lower()
        bonus = 1.0
        if (lc in focus_col_set) or any(t in lc for t in focus_terms):
            bonus = 10.0
        elif lc in _STATUS_COL_NAMES or lc in _MSG_COLS or "err" in lc:
            bonus = 6.0
        elif lc in _PRIORITY_ID_COLS:
            bonus = 5.0
        return (-bonus, orig_pos)

    ranked_cols = sorted(enumerate(varying_cols), key=lambda pair: _col_rank(pair[1], pair[0]))
    table_cols = [col for _, col in ranked_cols[:_TABLE_COLS]]
    if not table_cols:
        table_cols = ordered_cols[:_TABLE_COLS]

    scored_rows: list[tuple[float, int, dict[str, Any]]] = []
    for idx, rec in enumerate(arr):
        if isinstance(rec, dict):
            scored_rows.append((-_score_record(idx, rec, focus_terms), idx, rec))
        else:
            scored_rows.append((0.0, idx, {"value": rec}))
    scored_rows.sort(key=lambda item: (item[0], item[1]))
    chosen_rows = [(idx, rec, -neg_sc) for neg_sc, idx, rec in scored_rows[:_TABLE_ROWS]]
    if getattr(ctx, "picker", None) is not None and len(scored_rows) > _TABLE_ROWS:
        from ctx.digest.picker import UnitCandidate

        pool = scored_rows[:24]
        cands = [
            UnitCandidate(
                unit_id=str(idx),
                label=f"row:{idx}",
                text=_project(rec),
                heuristic_score=-neg_sc,
            )
            for neg_sc, idx, rec in pool
        ]
        picked = ctx.picker.rerank_units(
            cands,
            top_k=_TABLE_ROWS,
            question="Does this JSON record show a failure, anomaly, or direct answer for the engineer's task?",
        )
        rec_map = {str(idx): (idx, rec, -neg_sc) for neg_sc, idx, rec in pool}
        reranked_rows = [rec_map[u.unit_id] for u in picked if u.unit_id in rec_map]
        if reranked_rows:
            chosen_rows = reranked_rows[:_TABLE_ROWS]

    lines: list[str] = []
    if constants:
        lines.append("constant: " + " · ".join(constants[:8]))
    if distributions:
        dist_scope = (
            f"exact, all {fmt_int(len(count_rows))} rows"
            if exact_counts
            else f"sampled first {fmt_int(len(count_rows))} of {fmt_int(len(all_dict_rows))} rows"
        )
        lines.append("distribution: " + " · ".join(distributions[:3]) + f" ({dist_scope})")
    if omitted_noise:
        lines.append("columns omitted (noise): " + ", ".join(omitted_noise[:12]))

    total_flagged = sum(1 for neg_sc, _, _ in scored_rows if -neg_sc > 0)
    shown_flagged = sum(1 for _, _, sc in chosen_rows if sc > 0)
    if total_flagged > 0:
        if shown_flagged == total_flagged:
            all_flagged_complete = not omitted_noise
            if all_flagged_complete:
                visible_cols = set(table_cols) | const_set
                for _idx, rec, sc in chosen_rows:
                    if sc <= 0:
                        continue
                    if not set(rec.keys()).issubset(visible_cols):
                        all_flagged_complete = False
                        break
                    for c in table_cols:
                        if c in rec:
                            raw_cell = _cell_str(rec.get(c))
                            if clip_redacting(raw_cell, 48) != raw_cell:
                                all_flagged_complete = False
                                break
                    if not all_flagged_complete:
                        break
            suffix = " (all fields complete in table)" if all_flagged_complete else ""
            lines.append(
                f"flagged (exact): {fmt_int(shown_flagged)}/{fmt_int(total_flagged)} "
                f"matching/anomalous rows shown, 0 omitted{suffix}"
            )
        else:
            omitted_flagged = total_flagged - shown_flagged
            lines.append(
                f"flagged (exact): {fmt_int(shown_flagged)}/{fmt_int(total_flagged)} "
                f"matching/anomalous rows shown ({fmt_int(omitted_flagged)} omitted)"
            )

    addr_col = "line" if line_numbers is not None else "idx"
    lines.append("records (table):")
    lines.append("  " + " | ".join([addr_col] + [one_line(c) for c in table_cols]))
    for idx, rec, _sc in chosen_rows:
        addr = line_numbers[idx] if line_numbers is not None else idx
        cells = [
            clip_redacting(_cell_str(rec.get(c)), 48) if c in rec else "-"
            for c in table_cols
        ]
        lines.append("  " + " | ".join([str(addr)] + cells))

    for idx, _rec, sc in chosen_rows[:3]:
        if line_numbers is not None:
            ln = line_numbers[idx]
            lines.append(f"  row line {ln}: ctx get {rid}#stdout --lines {ln}:{ln}")
        elif ptr_prefix is not None:
            lines.append(f"  row {idx}: ctx get {rid}#stdout --json-pointer {ptr_prefix}/{idx}")
    if len(arr) > len(chosen_rows):
        lines.append(f"  … +{fmt_int(len(arr) - len(chosen_rows))} more records")
    return lines


def _project(rec: Any) -> str:
    """One deterministic line per record: scalar top-level fields only, nested
    containers collapsed to ``{…}`` / ``[…]``. Byte-stable (sorted keys)."""
    if isinstance(rec, dict):
        flat = {
            k: v
            for k, v in rec.items()
            if isinstance(v, (str, int, float, bool)) or v is None
        }
        s = json.dumps(flat, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    elif isinstance(rec, list):
        s = "[…]"
    else:
        s = json.dumps(rec, ensure_ascii=False)
    return s if len(s) <= HEAD_WIDTH else clip_redacting(s, HEAD_WIDTH - 1) + "…"


def _dominant_array(doc: Any) -> tuple[list[Any], str] | None:
    """The array a reader most likely wants to page through, plus its
    json-pointer prefix. Top-level list → the doc itself; else the first
    list-valued key (sorted, for determinism)."""
    if isinstance(doc, list):
        return doc, ""
    if isinstance(doc, dict):
        for k in sorted(doc.keys()):
            v = doc[k]
            if isinstance(v, list) and v:
                escaped = k.replace("~", "~0").replace("/", "~1")  # RFC 6901: escape ~ and / in the pointer segment
                # A key is payload text: one line, never a line break.
                return v, f"/{one_line(escaped)}"
    return None


def _shape(value: Any, depth: int = 0) -> str:
    if isinstance(value, dict):
        if depth >= 2:
            return "object"
        keys = sorted(value.keys())[:8]
        # Keys are payload text (and may hold any character): one line each.
        inner = ", ".join(f"{one_line(str(k))}: {_shape(value[k], depth + 1)}" for k in keys)
        more = "" if len(value) <= 8 else f", …+{len(value) - 8}"
        return "{" + inner + more + "}"
    if isinstance(value, list):
        if not value:
            return "array[0]"
        return f"array[{len(value)}] of {_shape(value[0], depth + 1)}"
    return type(value).__name__.replace("NoneType", "null").replace("str", "string").replace(
        "int", "number"
    ).replace("float", "number").replace("bool", "boolean")


class JsonProfile(Profile):
    version = "json/v1"

    def detect(self, ctx: DigestContext) -> str | None:
        text = ctx.stdout.text.lstrip()
        if not text or text[0] not in "{[":
            return None
        if not ctx.stdout.parsed_fully:
            return None
        try:
            self._doc = loads_fast(ctx.stdout.text)
        except json.JSONDecodeError:
            return None
        return "stdout parses as a single JSON document"

    def render(self, ctx: DigestContext) -> str:
        doc = self._doc
        summary = ["summary:", f"  shape (exact): {_shape(doc)}"]
        if isinstance(doc, list):
            summary.append(f"  records (exact): {fmt_int(len(doc))}")
        elif isinstance(doc, dict):
            summary.append(f"  top-level keys (exact): {fmt_int(len(doc))}")

        # Head-N record inlining: a shape line alone forces a re-fetch to see
        # any actual data. Inline the first records (scalar fields) + a span to
        # the rest, mirroring search/v1's top-matches+span. run:PENDING is
        # rewritten to the real id by render_run_digest.
        rid = "run:PENDING"
        head: list[str] = []
        dom = _dominant_array(doc)
        if dom is not None:
            arr, ptr_prefix = dom
            if _should_render_table(arr, ctx):
                head.extend(
                    _render_tabular_records(
                        arr,
                        ptr_prefix,
                        rid,
                        ctx,
                        complete_parse=bool(ctx.stdout.parsed_fully),
                    )
                )
            else:
                head.append("records (head):")
                for rec in arr[:HEAD_RECORDS]:
                    head.append("  " + _project(rec))
                if len(arr) > HEAD_RECORDS:
                    head.append(
                        f"  … +{fmt_int(len(arr) - HEAD_RECORDS)} more records · "
                        f"ctx get {rid}#stdout --json-pointer {ptr_prefix}/{HEAD_RECORDS}"
                    )

        suggestions = [
            f"ctx get {rid}#stdout --json-pointer /<path>",
            f"ctx stats {rid}",
        ]
        return "\n".join(
            ctx.header_lines()
            + summary
            + head
            + self.coverage_lines(ctx, 1)
            + self.next_lines(ctx, suggestions)
        )


class JsonLinesProfile(Profile):
    version = "jsonl/v1"

    def detect(self, ctx: DigestContext) -> str | None:
        lines = [ln for ln in ctx.stdout.text_lines[:50] if ln.strip()]
        if len(lines) < 2:
            return None
        parsed = []
        for ln in lines[:5]:
            try:
                parsed.append(loads_fast(ln))
            except json.JSONDecodeError:
                return None
        if not all(isinstance(p, dict) for p in parsed):
            return None
        self._sample = parsed
        return "first stdout lines each parse as JSON objects"

    def render(self, ctx: DigestContext) -> str:
        records = 0
        key_counter: Counter[str] = Counter()
        levels: Counter[str] = Counter()
        parsed_rows: list[dict[str, Any]] = []
        row_lines: list[int] = []
        for idx_line, ln in enumerate(ctx.stdout.text_lines, start=1):
            if not ln.strip():
                continue
            records += 1
            try:
                obj = loads_fast(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                key_counter.update(obj.keys())
                if len(parsed_rows) < _FULL_COUNT_LIMIT:
                    parsed_rows.append(obj)
                    row_lines.append(idx_line)
                lvl = obj.get("level") or obj.get("severity")
                if isinstance(lvl, str):
                    # Redact before case-folding: a lowercased token no longer
                    # matches its pattern (AKIA... -> akia...).
                    levels[redact_before_transform(lvl).lower()] += 1
        exact = ctx.stdout.parsed_fully
        label = "exact" if exact else "approximate"
        summary = [
            "summary:",
            f"  records ({label}): {fmt_int(records)}",
            "  fields ("
            + label
            + "): "
            + ", ".join(f"{one_line(k)}×{v}" for k, v in sorted(key_counter.most_common(8))),
        ]
        if levels:
            summary.append(
                f"  levels ({label}): "
                + " · ".join(f"{one_line(k)}:{v}" for k, v in sorted(levels.items()))
            )
        rid = "run:PENDING"
        suggestions = [
            f"ctx search {rid} '<pattern>' --context 1",
            f"ctx get {rid}#stdout --records 1:20",
        ]
        spans = ctx.focus_spans()
        shown = 0
        for stream, a, b, sample in spans:
            summary.append(f"  focus {stream}:L{a}-L{b}: {sample}")
            shown += 1
        # Wide record streams without log levels (e.g. NDJSON API/CI rows) keep
        # tabular projection above any evidence map; level-bearing log streams
        # stay compact and let the evidence map own error accounting.
        tab: list[str] = []
        if not levels and _should_render_table(parsed_rows, ctx):
            tab = _render_tabular_records(
                parsed_rows,
                None,
                rid,
                ctx,
                line_numbers=row_lines,
                complete_parse=bool(exact and len(parsed_rows) == records),
            )
        emap = self.evidence_map(ctx, above=summary + tab)
        if emap is not None:
            map_lines, map_next, r = emap
            total = ctx.stdout.lines + ctx.stderr.lines
            shown_spans = (
                (r.windows or 1)
                if not tab
                else max(r.windows or 1, min(len(parsed_rows), _TABLE_ROWS))
            )
            return "\n".join(
                ctx.header_lines() + summary + tab + map_lines
                + self.coverage_lines(ctx, shown_spans, max(0, total - r.excerpt_lines))
                + self.next_lines(ctx, map_next + suggestions[1:])
            )
        if not tab and _should_render_table(parsed_rows, ctx):
            tab = _render_tabular_records(
                parsed_rows,
                None,
                rid,
                ctx,
                line_numbers=row_lines,
                complete_parse=bool(exact and len(parsed_rows) == records),
            )
        if tab:
            return "\n".join(
                ctx.header_lines()
                + summary
                + tab
                + self.coverage_lines(ctx, min(len(parsed_rows), _TABLE_ROWS))
                + self.next_lines(ctx, suggestions)
            )
        return "\n".join(
            ctx.header_lines() + summary + self.coverage_lines(ctx, shown or 1) + self.next_lines(ctx, suggestions)
        )
