"""Comprehensive tests for CX1/1 wire format (src/ctx/wire.py) and benchmark."""

from __future__ import annotations

import json
import math
import random
from typing import Any

import pytest

from ctx.wire import (
    MAX_DEPTH,
    WIRE_MODES,
    WIRE_VERSION,
    decode_cx1,
    encode_cx1,
    format_structured,
    is_cx1,
    resolve_wire_mode,
)
from evals.wire_cx1_bench import (
    build_payloads,
    format_report,
    run_benchmark,
    strict_equal,
)
from evals.wire_cx1_bench import (
    main as bench_main,
)


def _assert_roundtrip(obj: Any, *, sort_keys: bool = True) -> str:
    encoded = encode_cx1(obj, sort_keys=sort_keys)
    assert is_cx1(encoded), f"encoded output missing {WIRE_VERSION} header: {encoded!r}"
    decoded = decode_cx1(encoded)
    assert strict_equal(decoded, obj), (
        f"round-trip mismatch:\n  input:   {obj!r}\n  encoded:\n{encoded}\n  decoded: {decoded!r}"
    )
    # Single trailing LF and CRLF must also decode losslessly.
    assert strict_equal(decode_cx1(encoded + "\n"), obj)
    assert strict_equal(decode_cx1(encoded.replace("\n", "\r\n") + "\r\n"), obj)
    return encoded


# ------------------------------------------------------------------ header / detection


def test_constants_and_is_cx1() -> None:
    assert WIRE_VERSION == "CX1/1"
    assert WIRE_MODES == ("default", "cx1")

    assert is_cx1("CX1/1\n~") is True
    assert is_cx1("CX1/1\r\n~") is True
    assert is_cx1("CX1/1") is True

    for bad in ("", "{}", "[]", "CX1/2\n~", "CX1/10\n~", " CX1/1\n~", "\nCX1/1\n~"):
        assert is_cx1(bad) is False
    assert is_cx1(None) is False  # type: ignore[arg-type]


# ------------------------------------------------------------------ scalars & edge strings


SCALAR_EDGE_CASES: list[Any] = [
    None,
    True,
    False,
    0,
    1,
    -1,
    42,
    -987654321,
    10**30,
    -(10**30),
    0.0,
    -0.0,
    1.0,
    -1.0,
    1e-6,
    1e20,
    -3.141592653589793,
    5e-324,
    # Strings that collide with scalar/syntax tokens
    "~",
    "T",
    "F",
    "^",
    "true",
    "false",
    "null",
    "0",
    "1",
    "-1",
    "42",
    "01",
    "-0",
    "+1",
    "1_000",
    "1.0",
    "0.0",
    "-3.14",
    "1e-6",
    "1e5",
    ".5",
    "1.",
    "nan",
    "NaN",
    "inf",
    "-inf",
    "Infinity",
    "-Infinity",
    "9" * 5000,
    "[]",
    "{}",
    "[1|2]",
    "[a",
    "{a",
    "]",
    "a]b",
    "@tbl",
    "@tbl a|b",
    "@end",
    "-",
    "- x",
    "- ",
    "--json",
    "-v",
    "key: val",
    "key:",
    "a.b-c: 1",
    "cannot assign: expected int",
    # Special characters, whitespace, delimiters, escapes, unicode
    "",
    " ",
    "   ",
    " leading",
    "trailing ",
    " both ",
    "a|b",
    "|",
    "a||b",
    "a:b",
    "run:4fee9717e4e1",
    "src/ctx/wire.py:42:7",
    "https://example.com/a:b?x=1",
    "a\nb",
    "a\r\nb",
    "a\rb",
    "a\tb",
    "a\x00b",
    "a\x1fb",
    "a\x7fb",
    "a\u2028b",
    "a\u2029b",
    "a\u0085b",
    "\u00a0nbsp",
    '"quoted"',
    'say "hi"',
    'back\\slash',
    "café — 日本語 🚀",
]


@pytest.mark.parametrize("value", SCALAR_EDGE_CASES)
def test_scalar_roundtrip_all_positions(value: Any) -> None:
    # 1. Root scalar
    _assert_roundtrip(value)
    # 2. Dict value
    _assert_roundtrip({"v": value})
    # 3. Single-element list (inline when short, block when long)
    _assert_roundtrip([value])
    # 4. Multi-element list alongside distinct types
    _assert_roundtrip([None, True, False, 0, 1, 1.0, value, "end"])
    # 5. Table cell alongside sparse absent row
    encoded_tbl = _assert_roundtrip([{"a": value, "b": 1}, {"b": 2}])
    assert "@tbl a|b" in encoded_tbl


def test_bool_int_float_str_type_separation() -> None:
    payload = {
        "b_true": True,
        "b_false": False,
        "i_one": 1,
        "i_zero": 0,
        "f_one": 1.0,
        "f_zero": 0.0,
        "f_neg_zero": -0.0,
        "s_one": "1",
        "s_one_dot_zero": "1.0",
        "s_true": "T",
        "s_false": "F",
        "s_null": "~",
        "null": None,
    }
    encoded = _assert_roundtrip(payload)
    decoded = decode_cx1(encoded)
    assert type(decoded["b_true"]) is bool and decoded["b_true"] is True
    assert type(decoded["b_false"]) is bool and decoded["b_false"] is False
    assert type(decoded["i_one"]) is int and decoded["i_one"] == 1
    assert type(decoded["i_zero"]) is int and decoded["i_zero"] == 0
    assert type(decoded["f_one"]) is float and decoded["f_one"] == 1.0
    assert type(decoded["f_zero"]) is float and math.copysign(1.0, decoded["f_zero"]) == 1.0
    assert type(decoded["f_neg_zero"]) is float and math.copysign(1.0, decoded["f_neg_zero"]) == -1.0
    assert type(decoded["s_one"]) is str
    assert type(decoded["s_one_dot_zero"]) is str
    assert type(decoded["s_true"]) is str
    assert type(decoded["s_false"]) is str
    assert type(decoded["s_null"]) is str
    assert decoded["null"] is None


@pytest.mark.parametrize("bad_float", [float("nan"), float("inf"), float("-inf")])
def test_encode_rejects_non_finite_floats(bad_float: float) -> None:
    with pytest.raises(ValueError):
        encode_cx1(bad_float)
    with pytest.raises(ValueError):
        encode_cx1({"x": bad_float})
    with pytest.raises(ValueError):
        encode_cx1([{"x": bad_float}, {"x": 1.0}])


# ------------------------------------------------------------------ containers, tables, keys


def test_empty_and_inline_containers() -> None:
    assert _assert_roundtrip({}) == "CX1/1\n{}"
    assert _assert_roundtrip([]) == "CX1/1\n[]"
    assert _assert_roundtrip([""]) == 'CX1/1\n[""]'
    assert _assert_roundtrip(["a", "b]"]) == "CX1/1\n[a|b]]"
    assert _assert_roundtrip(["]"]) == "CX1/1\n[]]"
    _assert_roundtrip({"empty_dict": {}, "empty_list": [], "empty_str_list": [""]})
    _assert_roundtrip([{}, [], {"k": []}, [""], [[]]])


def test_long_scalar_list_uses_block_form() -> None:
    items = [f"item_{i}_" + ("x" * 20) for i in range(6)]
    encoded = _assert_roundtrip(items)
    assert encoded.splitlines()[1].startswith("- ")


def test_homogeneous_table_with_sparse_optional_keys_and_sentinels() -> None:
    rows = [
        {"name": "alpha", "count": 1, "note": None, "tag": "^"},
        {"name": "beta", "tag": "~"},
        {},
        {"name": "gamma|delta", "count": 0, "ok": False},
    ]
    encoded = _assert_roundtrip(rows, sort_keys=True)
    assert "@tbl count|name|note|ok|tag" in encoded
    assert "^" in encoded
    assert '"^"' in encoded
    assert '"~"' in encoded

    decoded = decode_cx1(encoded)
    assert decoded[1] == {"name": "beta", "tag": "~"}
    assert "count" not in decoded[1]
    assert "note" not in decoded[1]
    assert decoded[2] == {}


def test_table_sort_keys_false_preserves_first_seen_column_order() -> None:
    rows = [
        {"zeta": 1, "alpha": 2},
        {"alpha": 3, "beta": 4},
    ]
    encoded = _assert_roundtrip(rows, sort_keys=False)
    assert encoded.splitlines()[1] == "@tbl zeta|alpha|beta"

    d = {"zeta": 1, "alpha": 2, "mid": 3}
    encoded_d = _assert_roundtrip(d, sort_keys=False)
    assert [line.split(":")[0] for line in encoded_d.splitlines()[1:]] == ["zeta", "alpha", "mid"]


def test_table_eligibility_boundaries() -> None:
    # Single row dict list is NOT a table
    enc_one = _assert_roundtrip([{"a": 1, "b": 2}])
    assert "@tbl" not in enc_one

    # All-empty dicts are NOT a table
    enc_empty_rows = _assert_roundtrip([{}, {}])
    assert "@tbl" not in enc_empty_rows

    # 12 columns IS a table
    row12 = {f"c{i}": i for i in range(12)}
    enc_12 = _assert_roundtrip([row12, dict(row12)])
    assert "@tbl " in enc_12

    # 13 columns is NOT a table
    row13 = {f"c{i}": i for i in range(13)}
    enc_13 = _assert_roundtrip([row13, dict(row13)])
    assert "@tbl" not in enc_13

    # Unsafe column name is NOT a table
    enc_unsafe_key = _assert_roundtrip([{"a b": 1}, {"a b": 2}])
    assert "@tbl" not in enc_unsafe_key

    # Non-scalar cell is NOT a table
    enc_nested_cell = _assert_roundtrip([{"a": 1}, {"a": [2, 3]}])
    assert "@tbl" not in enc_nested_cell


def test_non_identifier_dict_keys_and_deep_nesting() -> None:
    payload = {
        "": "empty-key",
        " ": "space-key",
        "foo bar": 1,
        "a:b": 2,
        "a: b": {"nested: key": [1, 2, {"deep key": True}]},
        'quote"key': "v",
        "line\nbreak": "multiline-key",
        "pipe|key": "pipe",
        "-": "dash-key",
        "café key": "unicode-key",
        "deep": {
            "lvl2": [
                {
                    "lvl3": {
                        "tbl": [
                            {"k": "v1", "n": 1},
                            {"k": "v2", "n": 2},
                        ],
                        "matrix": [
                            ["a", "b"],
                            [{"x": 1}, {"x": 2}],
                        ],
                    }
                }
            ]
        },
    }
    encoded = _assert_roundtrip(payload)
    assert "@tbl k|n" in encoded


def test_encode_error_handling_and_shared_dag_refs() -> None:
    # Shared non-circular reference is valid
    shared = {"x": 1, "y": "ok"}
    _assert_roundtrip({"a": shared, "b": shared})
    _assert_roundtrip([shared, shared])

    # Circular references raise ValueError
    cyc_dict: dict[str, Any] = {}
    cyc_dict["self"] = cyc_dict
    with pytest.raises(ValueError, match="Circular"):
        encode_cx1(cyc_dict)

    cyc_list: list[Any] = []
    cyc_list.append(cyc_list)
    with pytest.raises(ValueError, match="Circular"):
        encode_cx1(cyc_list)

    # Non-str dict keys and unsupported objects raise TypeError
    with pytest.raises(TypeError):
        encode_cx1({1: "a"})
    with pytest.raises(TypeError):
        encode_cx1({1: "a"}, sort_keys=False)
    with pytest.raises(TypeError):
        encode_cx1({1, 2, 3})
    with pytest.raises(TypeError):
        encode_cx1(object())


def test_randomized_property_roundtrip() -> None:
    rng = random.Random(20261201)
    tricky_strings = [
        "",
        "~",
        "T",
        "F",
        "^",
        "42",
        "1.0",
        "[]",
        "{}",
        "@tbl",
        "@end",
        "-",
        "- x",
        "a: b",
        "a:",
        "a|b",
        " lead",
        "trail ",
        "x\ny",
        "x\ty",
        '"q"',
        "run:1234",
        "normal text",
        "café",
    ]
    tricky_keys = ["a", "b_1", "c.d", "e-f", "", "has space", "k:v", "k: v", "p|q", "a\nb"]

    def gen_scalar() -> Any:
        kind = rng.randrange(6)
        if kind == 0:
            return None
        if kind == 1:
            return rng.choice([True, False])
        if kind == 2:
            return rng.choice([0, 1, -1, rng.randint(-10_000, 10_000)])
        if kind == 3:
            return rng.choice([0.0, -0.0, 1.0, -3.5, 1e-6, round(rng.uniform(-100, 100), 4)])
        return rng.choice(tricky_strings)

    def gen_value(depth: int) -> Any:
        if depth <= 0:
            return gen_scalar()
        kind = rng.randrange(5)
        if kind == 0:
            return gen_scalar()
        if kind == 1:
            # Candidate homogeneous table
            cols = rng.sample(["a", "b", "c", "d", "e"], k=rng.randint(1, 5))
            rows = []
            for _ in range(rng.randint(2, 5)):
                row = {}
                for c in cols:
                    if rng.random() > 0.25:
                        row[c] = gen_scalar()
                rows.append(row)
            return rows
        if kind == 2:
            return [gen_value(depth - 1) for _ in range(rng.randint(0, 4))]
        if kind == 3:
            return {
                rng.choice(tricky_keys): gen_value(depth - 1)
                for _ in range(rng.randint(0, 4))
            }
        return [gen_scalar() for _ in range(rng.randint(0, 6))]

    for i in range(250):
        sample = gen_value(depth=3)
        _assert_roundtrip(sample, sort_keys=(i % 2 == 0))


# ------------------------------------------------------------------ malformed input rejection


MALFORMED_CX1_INPUTS: list[tuple[str, str]] = [
    ("empty", ""),
    ("json_object", '{"a": 1}'),
    ("wrong_version", "CX1/2\n~"),
    ("header_only", "CX1/1"),
    ("header_only_nl", "CX1/1\n"),
    ("blank_body", "CX1/1\n\n"),
    ("blank_line_in_dict", "CX1/1\na: 1\n\nb: 2"),
    ("trailing_after_scalar", "CX1/1\nhello\nworld"),
    ("trailing_after_inline_list", "CX1/1\n[1|2]\n3"),
    ("trailing_after_table", "CX1/1\n@tbl a\n1\n@end\nextra: 2"),
    ("odd_indent", "CX1/1\na:\n   b: 1"),
    ("tab_indent", "CX1/1\na:\n\tb: 1"),
    ("unexpected_indent_jump", "CX1/1\na:\n    b: 1"),
    ("root_indented", "CX1/1\n  a: 1"),
    ("unterminated_table", "CX1/1\n@tbl a|b\n1|2"),
    ("stray_end", "CX1/1\n@end"),
    ("table_no_cols", "CX1/1\n@tbl\n@end"),
    ("table_empty_cols", "CX1/1\n@tbl \n@end"),
    ("table_bad_col", "CX1/1\n@tbl a|bad col\n1|2\n@end"),
    ("table_dup_col", "CX1/1\n@tbl a|a\n1|2\n@end"),
    ("table_too_few_cells", "CX1/1\n@tbl a|b\n1\n@end"),
    ("table_too_many_cells", "CX1/1\n@tbl a|b\n1|2|3\n@end"),
    ("table_empty_cell", "CX1/1\n@tbl a|b\n1|\n@end"),
    ("table_double_pipe", "CX1/1\n@tbl a|b|c\n1||3\n@end"),
    ("table_bad_indent", "CX1/1\na:\n  @tbl x\n    1\n  @end"),
    ("absent_outside_table_root", "CX1/1\n^"),
    ("absent_outside_table_dict", "CX1/1\na: ^"),
    ("absent_outside_table_list", "CX1/1\n- ^"),
    ("absent_outside_table_inline", "CX1/1\n[1|^]"),
    ("unterminated_quote", 'CX1/1\n"abc'),
    ("bad_json_escape", 'CX1/1\n"\\q"'),
    ("trailing_after_quote", 'CX1/1\n"abc" def'),
    ("trailing_after_quoted_cell", 'CX1/1\n["abc"x|1]'),
    ("unclosed_inline_list", "CX1/1\n[1|2"),
    ("inline_list_empty_cell", "CX1/1\n[1||2]"),
    ("inline_list_trailing_pipe", "CX1/1\n[1|]"),
    ("inline_list_leading_pipe", "CX1/1\n[|1]"),
    ("bare_open_brace", "CX1/1\n{a: 1}"),
    ("bare_unknown_directive", "CX1/1\n@unknown"),
    ("empty_block_after_key", "CX1/1\na:"),
    ("empty_block_before_sibling", "CX1/1\na:\nb: 1"),
    ("empty_block_after_dash", "CX1/1\n-"),
    ("empty_inline_after_key", "CX1/1\na: "),
    ("empty_inline_after_dash", "CX1/1\n- "),
    ("leading_space_unquoted_val", "CX1/1\na:  val"),
    ("trailing_space_unquoted_val", "CX1/1\na: val "),
    ("mixed_dict_and_list", "CX1/1\na: 1\n- 2"),
    ("mixed_list_and_dict", "CX1/1\n- 1\na: 2"),
    ("duplicate_dict_key", "CX1/1\na: 1\na: 2"),
    ("overflow_float", "CX1/1\n1e999"),
    ("unescaped_control_char", "CX1/1\nab\x00cd"),
    ("quoted_key_missing_space", 'CX1/1\n"a":1'),
]


@pytest.mark.parametrize("case_name,raw", MALFORMED_CX1_INPUTS, ids=lambda x: x if isinstance(x, str) else "")
def test_decode_rejects_malformed_input(case_name: str, raw: str) -> None:
    with pytest.raises(ValueError):
        decode_cx1(raw)


def test_decode_rejects_non_string() -> None:
    with pytest.raises(ValueError):
        decode_cx1(None)  # type: ignore[arg-type]


# ------------------------------------------------------------------ resolve_wire_mode & format_structured


def test_resolve_wire_mode_precedence_and_validation() -> None:
    # Default fallback
    assert resolve_wire_mode(env={}) == "default"
    assert resolve_wire_mode(env={"CTX_WIRE": ""}) == "default"
    assert resolve_wire_mode(env={"CTX_WIRE": "   "}) == "default"

    # Environment variable
    assert resolve_wire_mode(env={"CTX_WIRE": "cx1"}) == "cx1"
    assert resolve_wire_mode(env={"CTX_WIRE": " CX1 "}) == "cx1"
    assert resolve_wire_mode(env={"CTX_WIRE": "default"}) == "default"

    # compact=True overrides env
    assert resolve_wire_mode(compact=True, env={"CTX_WIRE": "default"}) == "cx1"
    assert resolve_wire_mode(compact=True, env={}) == "cx1"

    # explicit overrides compact AND env
    assert resolve_wire_mode("default", compact=True, env={"CTX_WIRE": "cx1"}) == "default"
    assert resolve_wire_mode("CX1", compact=False, env={"CTX_WIRE": "default"}) == "cx1"

    # Unknown mode raises ValueError
    with pytest.raises(ValueError):
        resolve_wire_mode("yaml", env={})
    with pytest.raises(ValueError):
        resolve_wire_mode("", env={})
    with pytest.raises(ValueError):
        resolve_wire_mode(env={"CTX_WIRE": "cx2"})


def test_format_structured_modes() -> None:
    obj = {
        "schema": "ctx.sample/v1",
        "rows": [{"id": 1, "ok": True}, {"id": 2, "ok": False}],
    }

    pretty = format_structured(obj, mode="default", indent=2, sort_keys=True)
    assert pretty == json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False)

    compact = format_structured(
        obj, mode="default", indent=None, sort_keys=True, separators=(",", ":")
    )
    assert compact == json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    cx1 = format_structured(obj, mode="cx1", sort_keys=True)
    assert is_cx1(cx1)
    assert strict_equal(decode_cx1(cx1), obj)

    with pytest.raises(ValueError):
        format_structured(obj, mode="bogus")


# ------------------------------------------------------------------ benchmark assertions


def test_cx1_benchmark_savings_and_lossless_guarantees(capsys: pytest.CaptureFixture[str]) -> None:
    specs = build_payloads()
    assert len(specs) >= 6

    report = run_benchmark(specs)
    assert report.wire_version == WIRE_VERSION
    assert report.overall.sample_count == len(specs)
    assert all(m.roundtrip_ok for m in report.metrics)

    # Required reduction gates on realistic tabular ctx payloads:
    # >= 25% byte reduction vs pretty JSON AND >= 15% byte reduction vs compact JSON.
    assert report.tabular_only.total_byte_savings_vs_pretty_pct >= 25.0
    assert report.tabular_only.total_byte_savings_vs_compact_pct >= 15.0
    assert report.tabular_only.min_byte_savings_vs_pretty_pct >= 25.0
    assert report.tabular_only.min_byte_savings_vs_compact_pct >= 15.0

    # Overall weighted savings across all payloads also clear both thresholds.
    assert report.overall.total_byte_savings_vs_pretty_pct >= 25.0
    assert report.overall.total_byte_savings_vs_compact_pct >= 15.0

    rendered = format_report(report)
    assert f"Samples: {len(specs)}" in rendered
    assert "Limitations:" in rendered
    assert "mean=" in rendered and "min=" in rendered and "max=" in rendered

    assert bench_main([]) == 0
    out = capsys.readouterr().out
    assert "CX1 Wire Format Benchmark (CX1/1)" in out


# ------------------------------------------------------------------ symmetric MAX_DEPTH = 128


def _nest_dict(depth: int, leaf: Any = 1) -> Any:
    cur: Any = leaf
    for _ in range(depth):
        cur = {"a": cur}
    return cur


def _nest_list(depth: int, leaf: Any = 1) -> Any:
    cur: Any = leaf
    for _ in range(depth):
        cur = [cur]
    return cur


def _raw_nested_dicts(depth: int, leaf: str = "1") -> str:
    lines = [WIRE_VERSION]
    for i in range(depth - 1):
        lines.append(f"{'  ' * i}a:")
    lines.append(f"{'  ' * (depth - 1)}a: {leaf}")
    return "\n".join(lines)


def _raw_nested_lists(depth: int, leaf: str = "1") -> str:
    lines = [WIRE_VERSION]
    for i in range(depth - 1):
        lines.append(f"{'  ' * i}-")
    lines.append(f"{'  ' * (depth - 1)}- {leaf}")
    return "\n".join(lines)


def test_max_depth_exact_boundary_roundtrip_and_rejection() -> None:
    assert MAX_DEPTH == 128
    expected_msg = r"CX1 nesting depth exceeds maximum \(128\)"

    # Exact MAX_DEPTH (128) round-trips cleanly across dicts, lists, mixed, inline leaves, and @tbl.
    _assert_roundtrip(_nest_dict(128, leaf="ok"))
    _assert_roundtrip(_nest_list(128, leaf=1))
    _assert_roundtrip(_nest_list(128, leaf="x" * 101))
    _assert_roundtrip(_nest_dict(127, leaf={}))
    _assert_roundtrip(_nest_list(127, leaf=[]))
    _assert_roundtrip(_nest_dict(126, leaf=[{"a": 1}, {"a": 2}]))

    mixed_128: Any = "leaf"
    for i in range(128):
        mixed_128 = {"k": mixed_128} if i % 2 == 0 else [mixed_128]
    _assert_roundtrip(mixed_128)

    # Exact MAX_DEPTH raw CX1 payloads decode cleanly.
    assert decode_cx1(_raw_nested_dicts(128)) == _nest_dict(128, leaf=1)
    assert decode_cx1(_raw_nested_lists(128)) == _nest_list(128, leaf=1)

    # Depth 129 and 500 raise ValueError (never RecursionError) in BOTH encode_cx1 and decode_cx1.
    for over_depth in (129, 500):
        with pytest.raises(ValueError, match=expected_msg):
            encode_cx1(_nest_dict(over_depth, leaf="ok"))
        with pytest.raises(ValueError, match=expected_msg):
            encode_cx1(_nest_list(over_depth, leaf=1))
        with pytest.raises(ValueError, match=expected_msg):
            encode_cx1(_nest_list(over_depth, leaf="x" * 101))
        with pytest.raises(ValueError, match=expected_msg):
            decode_cx1(_raw_nested_dicts(over_depth))
        with pytest.raises(ValueError, match=expected_msg):
            decode_cx1(_raw_nested_lists(over_depth))

    # Inline containers and @tbl rows at depth 129 are also rejected symmetrically.
    with pytest.raises(ValueError, match=expected_msg):
        encode_cx1(_nest_dict(128, leaf={}))
    with pytest.raises(ValueError, match=expected_msg):
        decode_cx1(_raw_nested_dicts(128, leaf="{}"))
    with pytest.raises(ValueError, match=expected_msg):
        encode_cx1(_nest_list(128, leaf=[]))
    with pytest.raises(ValueError, match=expected_msg):
        decode_cx1(_raw_nested_lists(128, leaf="[]"))
    with pytest.raises(ValueError, match=expected_msg):
        decode_cx1(_raw_nested_dicts(128, leaf="[1|2]"))
    with pytest.raises(ValueError, match=expected_msg):
        encode_cx1(_nest_dict(127, leaf=[{"a": 1}, {"a": 2}]))
    tbl_over = (
        [WIRE_VERSION]
        + [f"{'  ' * i}a:" for i in range(127)]
        + [f"{'  ' * 127}@tbl c", f"{'  ' * 127}1", f"{'  ' * 127}@end"]
    )
    with pytest.raises(ValueError, match=expected_msg):
        decode_cx1("\n".join(tbl_over))

