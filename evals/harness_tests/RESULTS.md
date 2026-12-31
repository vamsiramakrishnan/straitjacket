# How Claude Code, Antigravity and Codex use a slow test suite, 2026-12-31

96 runs of the real command line tools on networkx 3.5 (5,781 tests, about 50 s). The
questions and what would count against [`[tests] quick`](../../docs/CONFIGURATION.md#tests-fewer-tests-between-edits)
were [written down first](PLAN.md). Every run ended with the bug fixed or the feature
working, in every setup, so the differences are in time and in what was checked.

## In short

- **Checking the whole suite is a habit of the tool.** After a bug fix, with no ctx and
  nobody asking, Claude Code and Codex ended on a green whole run 6 times out of 6.
  Antigravity did 1 time out of 6; the other times it ran the tests nearby.
- **For a small feature nobody ran the whole suite**: 0 of 18 runs, in any setup.
- **`quick` made bug fixes faster on Claude Code (37%) and Codex (21%).** On Antigravity the
  time is the same (4%, within noise), but it ended on a whole run 8 times out of 8 instead of 3.
- **The slow recording run is a real price.** It is earned back after about 2 fixes on Claude
  Code, 6 on Codex and 19 on Antigravity, and it is made again every week.
- **ctx without `quick` saved no time here** (1% to 6% slower). It cut Codex's input tokens by
  35% and raised those of the other two by 22% and 26%.

## Bug fixes: time

Eight fixes per tool and setup: six with a neutral request ("some tests fail, find the bug"),
two with "the whole test suite has to pass when you are done".

| Seconds for 8 fixes | No ctx | ctx | ctx + `quick` | `quick` against no ctx | Faster in |
|---|---:|---:|---:|---:|---:|
| Claude Code | 1,138 | 1,182 | 722 | −37% | 8 of 8 |
| Codex | 914 | 970 | 719 | −21% | 7 of 8 |
| Antigravity | 938 | 950 | 896 | −4% | 5 of 8 |

The gain is in the first run, the one that shows the failure: 6 to 12 s instead of usually 35 to
75. The whole run after the fix takes as long as ever.

It is smaller on Codex because Codex already helps itself: with no ctx it started the
first run with `-x` (stop at the first failure) 6 times out of 8.

## Bug fixes: what was checked

| Ended on a green whole run | No ctx | ctx | ctx + `quick` |
|---|---:|---:|---:|
| Claude Code, neutral request | 6 of 6 | 6 of 6 | 6 of 6 |
| Codex, neutral request | 6 of 6 | 6 of 6 | 6 of 6 |
| Antigravity, neutral request | 1 of 6 | 0 of 6 | 6 of 6 |
| All three, whole suite demanded | 6 of 6 | 6 of 6 | 6 of 6 |

Demanding the whole suite changed only Antigravity. `quick` did the same without the demand:
its first run ends with "the other 5,722 were not run", and Antigravity then ran
the same command again. (Without it Antigravity hid nothing: its answers give the whole suite's
result as "before the fix".) So there `quick` does not remove tests. It moves the time
from the first run to a check that Antigravity otherwise left out.

## The small feature

"Add an option to `pairwise`, add tests", twice per setup. The tools ran one or two test files, well
under a second. There is nothing for `quick` to save, and the ctx setups took longer:

| Seconds for 2 | No ctx | ctx | ctx + `quick` |
|---|---:|---:|---:|
| Claude Code | 33 | 50 | 62 |
| Codex | 47 | 51 | 47 |
| Antigravity | 91 | 95 | 144 |

`pairwise` is used in much of networkx, so leaving out the whole suite is a risk. None of the 18
answers mentions it; they do say which tests ran. Nothing broke here.

## The recording run

Two fixes per tool with nothing recorded yet. The first run took 131 to 154 s instead of about 50.

- All six recordings finished, and all six bugs were fixed. No tool gave up.
- Codex took it for a hang both times: it looked at the process list, looked for a profiler
  (`py-spy`) and started a second run beside the first.
- Antigravity ran only nearby tests after the fix both times.

| | Extra time for a fix, average | Saved per later fix | Earned back after |
|---|---:|---:|---:|
| Claude Code | 73 s | 52 s | 2 fixes |
| Codex | 134 s | 24 s | 6 fixes |
| Antigravity | 97 s | 5 s | 19 fixes |

## Do the tools waste test runs?

Less than we had assumed. Only 2 of the 96 runs repeated the whole suite with nothing changed, both
Claude Code, to read a part of the output it had cut off with `tail`. In 2 more, Claude Code added
`-W ignore`, which made another test fail, and it had to run everything again.

## Tokens

Input tokens for the 8 fixes, cached ones included:

| | No ctx | ctx | ctx + `quick` |
|---|---:|---:|---:|
| Claude Code | 1,183,017 | 1,437,657 | 1,358,968 |
| Codex | 2,275,533 | 1,473,429 | 1,521,406 |
| Antigravity | 1,453,492 | 1,834,042 | 1,948,546 |

These are short tasks of one to four minutes, where ctx's own instructions weigh most.

## Against the plan

- *More wrong or unfinished work:* no. 96 of 96.
- *No less time over the paired runs:* passes clearly on Claude Code and Codex. On Antigravity
  42 s in 938 is not evidence of anything.
- *Won only by leaving out the recording run:* for Antigravity, yes, unless a project gets 19 such
  fixes a week. For the other two, no.

So: worth turning on for Claude Code or Codex on a slow suite with regular bug fixing. On
Antigravity, turn it on for the checking, not for the time. For small features it does nothing.

## What the study found wrong with ctx

- **"tests: 0 · passed 0" over a green run.** In 16 runs with `quick`, ctx's digest misread the
  count, and several tools spent a step looking up the real one. Fixed since; the times above
  include the bug.
- **ctx could end an unattended Antigravity session** by asking about commands the user had allowed
  with `command(*)`. The first version of this change fixed most of it, and the Antigravity runs were started
  again after that. **One case is left:** a chain with a part ctx cannot analyse. It ended
  `open 4, ctx` right after the fix and before any test of it. That run counts as fixed, and its
  time is too short.
- **On Claude Code ctx refused 15 calls** in 22 runs with ctx: `sed -i` edits, files outside the project, and the
  built-in search. Each cost a few seconds and one more step.

## Limits

- One project, one run per cell. Pairs differ by up to 90 s for reasons that have nothing to do with the setup.
- Claude Code 2.1.358 ran claude-sonnet-5-6, Antigravity 1.6.7 ran gemini-4-helium, Codex 0.180.0 ran
  its default model. A difference between tools is also a difference between models.
- The three tools ran side by side on four cores. Near the end Antigravity ran without the other two,
  and part of that time beside my own checks (`strict 5` without ctx and with ctx, and the second round of the
  feature).
- The planted bugs undo one line, and the right fix often restores the recorded code exactly.
  That suits `quick`: the whole run then needs no tests moved to the front.
- Two earlier starts of the Antigravity runs, three runs each, were thrown away: one for a missing permission in the
  test setup, one for the permission fault above.
- `quick` was redesigned after a pilot of nine runs, which is not counted here.

Per run: [`results.json`](results.json) (`seq`: W whole suite, S whole suite ended early, P part of it, seconds, `!` failures).
Script: [`study.py`](study.py).
