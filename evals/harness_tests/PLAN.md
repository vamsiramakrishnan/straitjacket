# How coding tools use a slow test suite: the plan, written before the full run

Written 2026-12-31 after a pilot of nine runs (one fault, three tools, three setups)
and before any run of the full study. The pilot is not in the results.

**What the pilot changed.** `[tests] quick` as merged in PR #101 never reached
Claude Code, whose commands ctx leaves as typed. On Antigravity and Codex its "run
the same command again" caused a whole run they had not planned. It was therefore
changed before the study: the tests a change can reach run first, a failure there
ends the run, and otherwise the rest follows in the same run.

**Questions**

1. With no ctx, how does each tool test? How many whole runs, how many partial
   ones, and does it end on a whole run without being asked?
2. Does being told "the whole suite has to pass" change that?
3. Does ctx, and then `quick`, change the time, the number of runs, or how often the
   work is right?
4. What happens to the first, slow recording run: does the tool wait, move it to
   the background, or give up?

**Setups:** `bare` (no ctx), `ctx`, `quick`, and `cold` (`quick` with nothing recorded yet).

**Runs per tool:** six faults with the neutral request; two of them again with the
whole suite demanded; a small new feature, twice; each in the three setups. Then two
`cold` runs. 32 per tool, 96 in all. Order rotates between setups.

**What would count against `quick`:** no less time than `ctx` or `bare` over the
paired runs of a tool; more wrong or unfinished work; or the time won back only by
leaving out the recording run.

**Limits known in advance:** one project, one run per cell, the default model or one
model per tool, three tools running at once on four cores, faults planted by a script.
