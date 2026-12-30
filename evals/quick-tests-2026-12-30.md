# Fewer tests between edits, 2026-12-30

Question: does [`[tests] quick`](../docs/CONFIGURATION.md#tests-fewer-tests-between-edits)
save time on a slow suite, and does it hide failures?

It runs only the tests an edit can reach, chosen by pytest-testmon 2.4.2, and
once those pass the same command runs the whole suite.

## Time, with planted faults

Each edit loses one return value or turns one condition round, in a random
function. The suite runs with the fault, again after the repair, and then whole.

| Suite | Edits | Whole suite | Quick run, average | Fault + repair, whole runs | Fault + repair + final whole run, quick | Saved |
|---|---:|---:|---:|---:|---:|---:|
| networkx 3.5, 5,781 tests | 8 | 62 s | 7 s | 1,104 s | 656 s | 41% |
| 40 of ctx's own test files, 960 tests | 5 | 70 s | 13 s | 686 s | 469 s | 32% |

- "Whole runs" counts the final whole run twice: a repair was timed once, not once per arm.
- **The first run is slower**, because testmon records: 176 s for networkx instead
  of 62, and 83 s for ctx instead of 70. On networkx that takes two repairs to earn back.
- Six of the networkx edits broke 103 tests between them. The quick runs showed all
  103. None of the ctx edits broke a test that passed before, so that row is about time only.
- Script: [`quick_tests_eval.py`](quick_tests_eval.py). It is a tidied copy of the
  one that made this table, so a seed picks other edits.

## What testmon misses

Measured before this was built, with testmon alone, on 53 edits to jinja2, click
and attrs and 4 to ctx (120 test files). In 5 of the 57 it reported only part of the failures, for
example 801 of 822 in jinja2, whose lexer is built once and then reused. The run was
still red all 5 times. A green run over a broken tree did not happen here, but it can:
testmon does not follow data files or child processes. That is why a quick run never
has the last word.

## Why small suites are left alone

On the same three small packages testmon took 41% off the test time of the fault
and repair runs. The recording run and a final whole run take that back: about 9%
slower in all, by estimate. Suites under 30 seconds are therefore not touched.
