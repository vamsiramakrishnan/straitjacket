"""Compact, deterministic, lossless wire format (CX1/1) for structured ctx payloads.

CX1/1 is a pure-stdlib, line-oriented serialization for JSON-compatible Python
values (``None``, ``bool``, ``int``, ``float``, ``str``, ``list``, ``dict``).
It eliminates repeated JSON syntax overhead and compresses homogeneous lists of
flat dicts into pipe-delimited ``@tbl ... @end`` blocks while guaranteeing exact
round-trip fidelity:

    decode_cx1(encode_cx1(obj)) == obj

with strict type preservation (``bool`` vs ``int`` vs ``float`` vs ``str``).
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from typing import Any

WIRE_VERSION = "CX1/1"
WIRE_MODES: tuple[str, ...] = ("default", "cx1")
MAX_DEPTH = 128

__all__ = [
    "MAX_DEPTH",
    "WIRE_MODES",
    "WIRE_VERSION",
    "decode_cx1",
    "encode_cx1",
    "format_structured",
    "is_cx1",
    "resolve_wire_mode",
]

_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_UNQUOTED_DICT_LINE_RE = re.compile(r"^([A-Za-z0-9_.-]+):(?: (.*))?$")
_INT_RE = re.compile(r"^(?:0|-?[1-9][0-9]*)$")
_FLOAT_RE = re.compile(
    r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+(?:[eE][+-]?[0-9]+)?|[eE][+-]?[0-9]+)$"
)

_RESERVED_SCALARS = frozenset({"~", "T", "F", "^", "-"})
_FORBIDDEN_LEADING = frozenset({'"', "[", "{", "@"})
_UNICODE_LINE_BREAKS = ("\u0085", "\u2028", "\u2029")

_MAX_TABLE_COLUMNS = 12
_MAX_INLINE_LIST_LEN = 100

_JSON_DECODER = json.JSONDecoder()
_ABSENT = object()


def is_cx1(text: str) -> bool:
    """Return True when ``text`` starts with the exact ``CX1/1`` header line."""
    if not isinstance(text, str) or not text:
        return False
    nl = text.find("\n")
    first = (text if nl == -1 else text[:nl]).removesuffix("\r")
    return first == WIRE_VERSION


def resolve_wire_mode(
    explicit: str | None = None,
    *,
    compact: bool = False,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve the active wire format mode.

    Precedence:
      1. ``explicit`` (if not ``None``)
      2. ``compact=True`` -> ``"cx1"``
      3. ``env["CTX_WIRE"]`` (defaults to ``os.environ`` when ``env is None``)
      4. ``"default"``

    Raises ``ValueError`` if an explicit or environment mode is unknown.
    """
    if explicit is not None:
        return _validate_mode(explicit, source="wire mode")
    if compact:
        return "cx1"
    source_env = os.environ if env is None else env
    raw_env = source_env.get("CTX_WIRE")
    if raw_env is not None and raw_env.strip() != "":
        return _validate_mode(raw_env, source="CTX_WIRE")
    return "default"


def _validate_mode(raw: str, *, source: str) -> str:
    normalized = raw.strip().lower() if isinstance(raw, str) else ""
    if normalized not in WIRE_MODES:
        raise ValueError(
            f"unknown {source} {raw!r}; expected one of {', '.join(WIRE_MODES)}"
        )
    return normalized


def format_structured(
    obj: Any,
    *,
    mode: str = "default",
    indent: int | None = 2,
    sort_keys: bool = True,
    ensure_ascii: bool = False,
    separators: tuple[str, str] | None = None,
) -> str:
    """Serialize ``obj`` in the selected structured wire mode (``default`` or ``cx1``)."""
    resolved = resolve_wire_mode(mode)
    if resolved == "cx1":
        return encode_cx1(obj, sort_keys=sort_keys)
    return json.dumps(
        obj,
        indent=indent,
        sort_keys=sort_keys,
        ensure_ascii=ensure_ascii,
        separators=separators,
        allow_nan=False,
    )


# ------------------------------------------------------------------ scalar codec


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (bool, int, float, str))


def _has_control_or_break(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or ch in _UNICODE_LINE_BREAKS:
            return True
    return False


def _looks_numeric(text: str) -> bool:
    if _INT_RE.fullmatch(text) or _FLOAT_RE.fullmatch(text):
        return True
    try:
        int(text)
        return True
    except ValueError:
        pass
    try:
        float(text)
        return True
    except ValueError:
        pass
    return False


def _is_safe_bare_str(text: str) -> bool:
    if not text:
        return False
    if text[0].isspace() or text[-1].isspace():
        return False
    if text in _RESERVED_SCALARS:
        return False
    if text[0] in _FORBIDDEN_LEADING or text.startswith("- "):
        return False
    if "|" in text or _has_control_or_break(text):
        return False
    if _UNQUOTED_DICT_LINE_RE.match(text):
        return False
    return not _looks_numeric(text)


def _quote_json_str(text: str) -> str:
    quoted = json.dumps(text, ensure_ascii=False)
    if "\u2028" in quoted or "\u2029" in quoted or "\u0085" in quoted:
        quoted = (
            quoted.replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
            .replace("\u0085", "\\u0085")
        )
    return quoted


def _encode_scalar(value: Any) -> str:
    if value is None:
        return "~"
    if type(value) is bool:
        return "T" if value else "F"
    if isinstance(value, bool):
        return "T" if value else "F"
    if isinstance(value, int):
        return str(int(value))
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"cannot encode non-finite float: {value!r}")
        return repr(float(value))
    if isinstance(value, str):
        if _is_safe_bare_str(value):
            return value
        return _quote_json_str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not CX1 serializable")


def _encode_key(key: Any) -> str:
    if not isinstance(key, str):
        raise TypeError(f"CX1 dict keys must be str, got {type(key).__name__}")
    if _KEY_RE.fullmatch(key):
        return key
    return _quote_json_str(key)


def _decode_quoted_str(token: str, line_no: int) -> str:
    try:
        value, end = _JSON_DECODER.raw_decode(token, 0)
    except json.JSONDecodeError as exc:
        raise ValueError(f"line {line_no}: malformed quoted string: {exc}") from exc
    if not isinstance(value, str) or end != len(token):
        raise ValueError(f"line {line_no}: trailing characters after quoted string")
    return value


def _decode_bare_scalar(token: str, line_no: int) -> Any:
    if not token:
        raise ValueError(f"line {line_no}: empty scalar token")
    if token[0].isspace() or token[-1].isspace():
        raise ValueError(f"line {line_no}: unquoted leading or trailing whitespace")
    if _has_control_or_break(token):
        raise ValueError(f"line {line_no}: unescaped control character in scalar")
    if "|" in token:
        raise ValueError(f"line {line_no}: unquoted '|' in scalar")
    if token[0] in _FORBIDDEN_LEADING or token == "-" or token.startswith("- "):
        raise ValueError(f"line {line_no}: unexpected structural token {token!r}")
    if token == "^":
        raise ValueError(f"line {line_no}: absent sentinel '^' is only valid inside @tbl")
    if token == "~":
        return None
    if token == "T":
        return True
    if token == "F":
        return False
    if _INT_RE.fullmatch(token):
        return int(token)
    if _FLOAT_RE.fullmatch(token):
        val = float(token)
        if not math.isfinite(val):
            raise ValueError(f"line {line_no}: non-finite float literal {token!r}")
        return val
    return token


def _decode_scalar(token: str, line_no: int = 1) -> Any:
    if not token:
        raise ValueError(f"line {line_no}: empty scalar token")
    if token[0] == '"':
        return _decode_quoted_str(token, line_no)
    return _decode_bare_scalar(token, line_no)


# ------------------------------------------------------------------ encoder


def _table_columns(items: list[Any] | tuple[Any, ...], *, sort_keys: bool) -> list[str] | None:
    """Return table column list if ``items`` qualifies for ``@tbl``, else ``None``."""
    if len(items) < 2:
        return None
    seen_keys: dict[str, None] = {}
    for row in items:
        if not isinstance(row, dict):
            return None
        for k, v in row.items():
            if not isinstance(k, str) or not _KEY_RE.fullmatch(k):
                return None
            if not _is_scalar(v):
                return None
            if k not in seen_keys:
                seen_keys[k] = None
                if len(seen_keys) > _MAX_TABLE_COLUMNS:
                    return None
    if not seen_keys:
        return None
    cols = list(seen_keys.keys())
    if sort_keys:
        cols.sort()
    return cols


def _try_inline_value(value: Any, *, sort_keys: bool) -> str | None:
    """Return single-line representation when ``value`` renders inline, else ``None``."""
    if _is_scalar(value):
        return _encode_scalar(value)
    if isinstance(value, dict):
        if not value:
            return "{}"
        return None
    if isinstance(value, (list, tuple)):
        if not value:
            return "[]"
        if all(_is_scalar(item) for item in value):
            encoded_items = [_encode_scalar(item) for item in value]
            rendered = "[" + "|".join(encoded_items) + "]"
            if len(rendered) <= _MAX_INLINE_LIST_LEN:
                return rendered
        return None
    raise TypeError(f"Object of type {type(value).__name__} is not CX1 serializable")


def _check_depth(depth: int) -> None:
    if depth > MAX_DEPTH:
        raise ValueError(f"CX1 nesting depth exceeds maximum ({MAX_DEPTH})")


def _emit_value(
    value: Any,
    indent: int,
    out: list[str],
    *,
    sort_keys: bool,
    seen: set[int],
    depth: int = 0,
) -> None:
    prefix = " " * indent
    if _is_scalar(value):
        out.append(f"{prefix}{_encode_scalar(value)}")
        return

    if not isinstance(value, (dict, list, tuple)):
        raise TypeError(f"Object of type {type(value).__name__} is not CX1 serializable")

    obj_id = id(value)
    if obj_id in seen:
        raise ValueError("Circular reference detected")

    next_depth = depth + 1
    _check_depth(next_depth)

    inline = _try_inline_value(value, sort_keys=sort_keys)
    if inline is not None:
        out.append(f"{prefix}{inline}")
        return

    seen.add(obj_id)
    try:
        if isinstance(value, dict):
            items = sorted(value.items(), key=lambda kv: _ensure_str_key(kv[0])) if sort_keys else list(value.items())
            for k, v in items:
                ek = _encode_key(k)
                v_inline = _try_inline_value(v, sort_keys=sort_keys)
                if v_inline is not None:
                    if isinstance(v, (dict, list, tuple)):
                        _check_depth(next_depth + 1)
                    out.append(f"{prefix}{ek}: {v_inline}")
                else:
                    out.append(f"{prefix}{ek}:")
                    _emit_value(v, indent + 2, out, sort_keys=sort_keys, seen=seen, depth=next_depth)
            return

        if isinstance(value, (list, tuple)):
            cols = _table_columns(value, sort_keys=sort_keys)
            if cols is not None:
                _check_depth(next_depth + 1)
                out.append(f"{prefix}@tbl {'|'.join(cols)}")
                for row in value:
                    cells = [
                        _encode_scalar(row[col]) if col in row else "^"
                        for col in cols
                    ]
                    out.append(f"{prefix}{'|'.join(cells)}")
                out.append(f"{prefix}@end")
                return

            for item in value:
                item_inline = _try_inline_value(item, sort_keys=sort_keys)
                if item_inline is not None:
                    if isinstance(item, (dict, list, tuple)):
                        _check_depth(next_depth + 1)
                    out.append(f"{prefix}- {item_inline}")
                else:
                    out.append(f"{prefix}-")
                    _emit_value(item, indent + 2, out, sort_keys=sort_keys, seen=seen, depth=next_depth)
            return

        raise TypeError(f"Object of type {type(value).__name__} is not CX1 serializable")
    finally:
        seen.remove(obj_id)


def _ensure_str_key(key: Any) -> str:
    if not isinstance(key, str):
        raise TypeError(f"CX1 dict keys must be str, got {type(key).__name__}")
    return key


def encode_cx1(obj: Any, *, sort_keys: bool = True) -> str:
    """Encode a JSON-compatible Python object into deterministic ``CX1/1`` text."""
    lines: list[str] = [WIRE_VERSION]
    _emit_value(obj, 0, lines, sort_keys=sort_keys, seen=set(), depth=0)
    return "\n".join(lines)


# ------------------------------------------------------------------ decoder


def _split_indent(line: str, line_no: int) -> tuple[int, str]:
    if not line:
        raise ValueError(f"line {line_no}: unexpected blank line")
    stripped = line.lstrip(" ")
    indent = len(line) - len(stripped)
    if stripped.startswith("\t"):
        raise ValueError(f"line {line_no}: tabs are not allowed in indentation")
    if indent % 2 != 0:
        raise ValueError(
            f"line {line_no}: indentation must be a multiple of 2 spaces (got {indent})"
        )
    if not stripped:
        raise ValueError(f"line {line_no}: whitespace-only line")
    return indent, stripped


def _split_pipe_cells(text: str, *, allow_absent: bool, line_no: int) -> list[Any]:
    if not text:
        raise ValueError(f"line {line_no}: empty pipe-delimited content")
    cells: list[Any] = []
    pos = 0
    length = len(text)
    while True:
        if pos >= length:
            raise ValueError(f"line {line_no}: trailing '|' with empty cell")
        if text[pos] == '"':
            try:
                value, end = _JSON_DECODER.raw_decode(text, pos)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"line {line_no}: malformed quoted cell: {exc}"
                ) from exc
            if not isinstance(value, str):
                raise ValueError(f"line {line_no}: expected quoted string cell")
            cells.append(value)
            if end == length:
                break
            if text[end] != "|":
                raise ValueError(
                    f"line {line_no}: expected '|' after quoted string cell"
                )
            pos = end + 1
        else:
            bar = text.find("|", pos)
            raw = text[pos:] if bar == -1 else text[pos:bar]
            if not raw:
                raise ValueError(f"line {line_no}: empty unquoted cell")
            if raw == "^":
                if not allow_absent:
                    raise ValueError(
                        f"line {line_no}: absent sentinel '^' is only valid inside @tbl"
                    )
                cells.append(_ABSENT)
            else:
                cells.append(_decode_bare_scalar(raw, line_no))
            if bar == -1:
                break
            pos = bar + 1
    return cells


def _decode_inline_value(text: str, line_no: int, depth: int = 0) -> Any:
    if not text:
        raise ValueError(f"line {line_no}: empty inline value")
    if text == "{}":
        _check_depth(depth + 1)
        return {}
    if text == "[]":
        _check_depth(depth + 1)
        return []
    if text[0] == "[":
        _check_depth(depth + 1)
        if not text.endswith("]"):
            raise ValueError(f"line {line_no}: unclosed inline list")
        inner = text[1:-1]
        return _split_pipe_cells(inner, allow_absent=False, line_no=line_no)
    return _decode_scalar(text, line_no)


def _try_parse_dict_line(content: str, line_no: int) -> tuple[str, str | None] | None:
    """Return ``(key, inline_rest_or_None)`` if ``content`` is a dict entry, else ``None``."""
    if content.startswith('"'):
        try:
            key, end = _JSON_DECODER.raw_decode(content, 0)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {line_no}: malformed quoted string: {exc}") from exc
        if not isinstance(key, str):
            raise ValueError(f"line {line_no}: expected string key")
        rest = content[end:]
        if rest == "":
            return None
        if rest == ":":
            return (key, None)
        if rest.startswith(": "):
            return (key, rest[2:])
        raise ValueError(
            f"line {line_no}: unexpected characters after quoted string: {rest!r}"
        )

    match = _UNQUOTED_DICT_LINE_RE.match(content)
    if match is None:
        return None
    key = match.group(1)
    rest_val = match.group(2)
    return (key, rest_val)


def _parse_table(
    lines: list[str], idx: int, expected_indent: int, depth: int = 0
) -> tuple[list[dict[str, Any]], int]:
    list_depth = depth + 1
    _check_depth(list_depth)
    line_no = idx + 2
    _, content = _split_indent(lines[idx], line_no)
    if not content.startswith("@tbl "):
        raise ValueError(f"line {line_no}: @tbl header requires column names")
    header_spec = content[5:]
    if not header_spec:
        raise ValueError(f"line {line_no}: @tbl header has no columns")
    cols = header_spec.split("|")
    seen_cols: set[str] = set()
    for col in cols:
        if not col or not _KEY_RE.fullmatch(col):
            raise ValueError(f"line {line_no}: invalid @tbl column name {col!r}")
        if col in seen_cols:
            raise ValueError(f"line {line_no}: duplicate @tbl column name {col!r}")
        seen_cols.add(col)

    rows: list[dict[str, Any]] = []
    idx += 1
    while idx < len(lines):
        row_line_no = idx + 2
        r_indent, r_content = _split_indent(lines[idx], row_line_no)
        if r_indent != expected_indent:
            raise ValueError(
                f"line {row_line_no}: unexpected indent inside @tbl "
                f"(expected {expected_indent}, got {r_indent})"
            )
        if r_content == "@end":
            return rows, idx + 1
        _check_depth(list_depth + 1)
        cells = _split_pipe_cells(r_content, allow_absent=True, line_no=row_line_no)
        if len(cells) != len(cols):
            raise ValueError(
                f"line {row_line_no}: @tbl row has {len(cells)} cells, expected {len(cols)}"
            )
        row: dict[str, Any] = {}
        for col, cell in zip(cols, cells):
            if cell is not _ABSENT:
                row[col] = cell
        rows.append(row)
        idx += 1

    raise ValueError(f"line {line_no}: unterminated @tbl block (missing @end)")


def _parse_list(
    lines: list[str], idx: int, expected_indent: int, depth: int = 1
) -> tuple[list[Any], int]:
    _check_depth(depth)
    items: list[Any] = []
    while idx < len(lines):
        line_no = idx + 2
        l_indent, l_content = _split_indent(lines[idx], line_no)
        if l_indent < expected_indent:
            break
        if l_indent > expected_indent:
            raise ValueError(
                f"line {line_no}: unexpected indent {l_indent} inside list at indent {expected_indent}"
            )
        if l_content == "-":
            val, idx = _parse_block(lines, idx + 1, expected_indent + 2, depth=depth)
            items.append(val)
        elif l_content.startswith("- "):
            items.append(_decode_inline_value(l_content[2:], line_no, depth=depth))
            idx += 1
        else:
            raise ValueError(
                f"line {line_no}: expected list item '-' at indent {expected_indent}"
            )
    return items, idx


def _parse_dict(
    lines: list[str], idx: int, expected_indent: int, depth: int = 1
) -> tuple[dict[str, Any], int]:
    _check_depth(depth)
    mapping: dict[str, Any] = {}
    while idx < len(lines):
        line_no = idx + 2
        d_indent, d_content = _split_indent(lines[idx], line_no)
        if d_indent < expected_indent:
            break
        if d_indent > expected_indent:
            raise ValueError(
                f"line {line_no}: unexpected indent {d_indent} inside mapping at indent {expected_indent}"
            )
        parsed = _try_parse_dict_line(d_content, line_no)
        if parsed is None:
            raise ValueError(
                f"line {line_no}: expected mapping entry at indent {expected_indent}"
            )
        key, inline_rest = parsed
        if key in mapping:
            raise ValueError(f"line {line_no}: duplicate mapping key {key!r}")
        if inline_rest is None:
            val, idx = _parse_block(lines, idx + 1, expected_indent + 2, depth=depth)
            mapping[key] = val
        else:
            mapping[key] = _decode_inline_value(inline_rest, line_no, depth=depth)
            idx += 1
    return mapping, idx


def _parse_block(
    lines: list[str], idx: int, expected_indent: int, depth: int = 0
) -> tuple[Any, int]:
    _check_depth(depth)
    if idx >= len(lines):
        raise ValueError("unexpected end of CX1 input")
    line_no = idx + 2
    indent, content = _split_indent(lines[idx], line_no)
    if indent != expected_indent:
        raise ValueError(
            f"line {line_no}: expected indent {expected_indent}, got {indent}"
        )

    if content == "@tbl" or content.startswith("@tbl "):
        return _parse_table(lines, idx, expected_indent, depth=depth)
    if content == "-" or content.startswith("- "):
        return _parse_list(lines, idx, expected_indent, depth=depth + 1)
    if _try_parse_dict_line(content, line_no) is not None:
        return _parse_dict(lines, idx, expected_indent, depth=depth + 1)
    return _decode_inline_value(content, line_no, depth=depth), idx + 1


def decode_cx1(text: str) -> Any:
    """Strictly decode a ``CX1/1`` payload back to Python values.

    Raises ``ValueError`` on missing/unknown header or malformed syntax.
    """
    if not isinstance(text, str) or not text:
        raise ValueError("CX1 payload must be a non-empty string")
    normalized = text.replace("\r\n", "\n").removesuffix("\n")
    lines = normalized.split("\n")
    if not lines or lines[0] != WIRE_VERSION:
        got = lines[0] if lines else ""
        raise ValueError(f"invalid CX1 header {got!r}; expected {WIRE_VERSION!r}")
    body = lines[1:]
    if not body:
        raise ValueError("CX1 payload has no body after header")
    value, next_idx = _parse_block(body, 0, 0, depth=0)
    if next_idx != len(body):
        raise ValueError(
            f"line {next_idx + 2}: unexpected trailing content after root value"
        )
    return value
