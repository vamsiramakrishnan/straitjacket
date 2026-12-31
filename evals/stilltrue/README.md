# StillTrue

An agent runs the tests, they pass, it edits one more function. Which of those
results still hold? StillTrue scores the answer. It needs no ctx, and any tool,
model or CI product can enter.

**Status:** version 0, a working seed. Python tests and one kind of edit only.

## The score

Two numbers, in this order:

1. **Wrongly kept:** results an entry says still hold, that fail when run again.
   An entry with any of these is not ranked. One is a false "tests pass".
2. **Rightly kept:** of the results that do still hold, how many the entry kept.
   Each one it drops is a test run for nothing.

Calling everything stale scores zero on the first and zero on the second. The
truth comes from running every test again on every edited copy. No model judges.

## First results, 2026-12-30

Three packages, 28 random edits, 784 results: 73 broke and 711 still held.

| Entry | Wrongly kept (of 73) | Rightly kept (of 711) |
|---|---:|---:|
| `functions`: dropped if the test entered the edited function | **0** | **615 (86%)** |
| `files`: dropped if the test opened the edited file | 0 | 112 (16%) |
| `tree`: any edit drops everything | 0 | 0 |
| gemini-4-helium, shown the diff and the test names | 26 | 675 (95%) |
| gemini-3.6-flash, the same | 28 | 611 (86%) |
| gemini-3.5-flash-lite, the same | 37 | 672 (95%) |
| `trust`: nothing is ever dropped | 73 | 711 |

Packages: jinja2 (12 edits, seed 101), click (8, seed 102), attrs (8, seed 103),
from their sdists: attrs-26.1.0, click-8.5.1, jinja2-3.1.6. The method was worked out on 40 other edits
to the same packages (seeds 1 to 4), where `functions` also kept nothing wrongly.

## What this does not show

- **Only edits inside a function that already existed.** Tracing which functions
  ran can miss an added override, a changed constant, a data file, a setting or a
  new dependency. Those are the next levels, and `functions` is expected to fail
  some of them as it stands.
- **The technique is not new.** Choosing tests by the code they ran is known as
  regression test selection; pytest-testmon does it for Python. What is measured
  here is whether an agent's earlier claims survive its later edits.
- The models saw the diff and test names, not the source, and could not use
  tools. An agent with tools may do better. Three models from one
  vendor, asked once each, do not stand for models in general.
- The edits are synthetic: a returned value becomes `None`, or a condition flips.
- 0 of 73 is a small sample, and results of one edit are not independent.

## Enter

```bash
python -m pip download --no-deps --no-binary :all: jinja2   # then unpack it
python evals/stilltrue/stilltrue.py build ./jinja2-src jinja2 12 101 /tmp/st
python evals/stilltrue/stilltrue.py score /tmp/st functions trust "cmd:./my-entry"
```

`cmd:` runs your program once per edit. It reads
`{"before": DIR, "after": DIR, "diff": TEXT, "claims": [...]}` on stdin and
prints `{"stands": [...]}`. It may run tests; the time it took is reported.
Do not read `cases.json`, which holds the truth. `build` runs the package's own
tests, so use code you trust. It needs Python 3.12 or later, on Linux or macOS.

## Before it can be called a standard

- Levels 2 to 5: added and moved code, data and settings, chains of edits, and
  languages other than Python.
- Hidden seeds, run by someone other than the entrants. The authors of an entry
  must not be the only ones who score it.
- Entries by tools we did not write, pytest-testmon first.
