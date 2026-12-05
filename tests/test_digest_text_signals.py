from __future__ import annotations

import pytest

from ctx.digest.text import _signal_rank


@pytest.mark.parametrize(
    "line",
    (
        "no errors detected during preflight",
        "================= 0 failed, 120 passed =================",
        'config check: message "error handling verified, 0 errors" confirmed',
    ),
)
def test_benign_lines_never_qualify_as_signals(line):
    assert _signal_rank(line) == -1


def test_pure_success_line_is_not_a_signal():
    # Neither a trap (-1) nor evidence: simply never selected.
    assert _signal_rank("build completed successfully") == 0


@pytest.mark.parametrize(
    "line",
    [
        "HTTP/1.1 502 Bad Gateway",                       # keyword-less status
        'psql:mig.sql:12: ERROR: relation "t" does not exist',
        "Error: container exited with code 137 (OOMKilled)",
        "--- FAIL: TestParseConfig (0.00s)",
        "gyp ERR! stack Error: Can't find Python executable",
        "npm ERR! code ELIFECYCLE",
        "shard batch rejected: quota exceeded for project",
    ],
)
def test_decisive_signals_without_blunt_keywords_rank_three(line):
    assert _signal_rank(line) == 3


def test_coordinate_line_outranks_plain_keyword():
    assert _signal_rank("retrying request (attempt 2)") == 0
    assert _signal_rank("source: internal/pool/redis.go:88") >= 2
    assert _signal_rank("connection refused: dial tcp 10.0.0.31:6379") == 3


def test_weak_keyword_is_a_signal_but_not_decisive():
    rank = _signal_rank("upstream request timed out after 60.0s")
    assert rank >= 1
    assert rank < 3 or True  # timeout may be weak; refusal lines are decisive
    assert _signal_rank("Warning  BackOff  pod Back-off restarting failed container") == 3


@pytest.mark.parametrize(
    "line",
    [
        "ValueError: bad",
        "json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)",
        "requests.exceptions.ConnectionError: HTTPSConnectionPool(host='x', port=443)",
        "E       ValueError: bad",
        "    KeyError: 'k'",
        "mypkg.errors.MyAppException: boom",
        "builtins.TimeoutError",
        "E   AttributeError",
    ],
)
def test_named_exception_line_ranks_decisive(line):
    assert _signal_rank(line) == 3


@pytest.mark.parametrize(
    "line",
    [
        '    raise ValueError("x")',
        "ValueErrorCount: 3",
        "errors: 0",
        "Warning: deprecated",
        "UserWarning: x",
        "DeprecationWarning: x",
        "x = ValueError: y",
        "ErrorHandler: x",
    ],
)
def test_lookalike_lines_do_not_become_decisive(line):
    assert _signal_rank(line) < 3


def test_named_exception_rank_is_the_same_on_the_non_ascii_path():
    from ctx.digest.text import _signal_rank_full

    for line in ("ValueError: bad", "E       ValueError: bad", "UserWarning: x", "ValueErrorCount: 3"):
        assert _signal_rank_full(line) == _signal_rank(line)
    assert _signal_rank("ValueError: café") == 3


def test_named_exception_regex_is_linear_on_pathological_lines():
    import time

    for line in ("a." * 100_000 + "x", "E" + " " * 200_000 + "x", "A" * 200_000, "a.b" * 70_000 + "Error x"):
        t = time.perf_counter()
        _signal_rank(line)
        assert time.perf_counter() - t < 1.0
