# Antigravity SDK: grep or a code tool, pre-registered comparison

Written 2026-12-18.

Evidence: live, 2026-12-18. google-antigravity 0.1.24 SDK, model
`gemini-4-hydrogen` (all 110 model requests), ctx 1.8.0 from straitjacket
`3a2a070`, 12 runs. The numbers below were recounted from the SDK transcripts
and are replayed, model-free, from the committed record:

- Record: [`agy-code-profile-2026-12-18.json`](agy-code-profile-2026-12-18.json).
  Per run it holds the counts, tokens and cost, the final answer (workspace
  paths replaced by `<ws>/`) and every `ctx_code` script the model wrote.
- Replay: `python evals/agy_code_profile.py`. It regenerates the fixture with
  [`agy_code_fixture.py`](agy_code_fixture.py), re-grades every recorded answer
  with [`agy_code_graders.py`](agy_code_graders.py), recounts the scripts and
  exits 1 if any count it checks differs: the fixture's size and truth, the
  number of runs and model requests, every answer's grade, the timeouts and
  the script census. It does not compare the table's tokens, cost and wall
  time, the byte ranges or the criterion means with the record; those were
  copied from it. `tests/test_agy_code_profile_receipt.py` runs it.

Not done: the arm runner is not committed. It ran the model's script with
`exec` inside the SDK worker, which is the defect the shipped `ctx_code`
removes by running scripts through `ToolSession.eval`; the transcripts and run
workspaces were not committed either, so the two statements read only from
them (what made the runs time out, and how long scripts ran) cannot be
replayed. The shipped `code` profile was not part of this comparison. One
model, two tasks, n = 2 per cell.

## Question and criteria

Does a code tool make the model write one script instead of grepping, and
does that change what it gets right? The criteria were written before the
first run:

1. Correctness at least that of the best other arm on both tasks.
2. `ctx_code` used in at least 3 of 4 runs, with fewer grep-like calls than
   both other arms.
3. Mean total tokens not above the default arm on either task.
4. No defect that invalidates the comparison.

If criterion 1 or 4 fails, do not land the tool.

## Fixture and arms

`agy_code_fixture.py` with seed 20261218 builds 42 Python files. Every run got
a freshly generated, byte-identical copy. The prompts forbid changing files;
the run workspaces were not kept, so whether a run changed one is not recorded.

- T1: the bare-statement call sites of `charge()`, grouped by package. Truth:
  14 sites (billing 4, orders 4, notifications 3, reporting 3).
  `grep -rnE '\bcharge\(' --include='*.py' .` finds 36 lines; 22 are decoys
  (definitions, docstrings, a comment, strings, assignments, a return,
  conditions, yields, test uses).
- T2: the environment variables the code reads, their defaults, and which
  ones disagree. Truth: 10 variables, 4 of them with disagreeing defaults.

Arms, each with budgets of 40 model calls, 80 tool calls and 300 s per run,
and `policies=[policy.allow_all()]` (google-antigravity 0.1.24 refused the
empty list ctx-agy passed at the time):

- `default`: the ctx-agy `command-output` profile.
- `full`: `--tool-profile full`.
- `codemode`: a prototype. `full` without `view_file` and `search_dir`, plus
  `ctx_code(script)` with a `ws` helper (`files`, `read`, `search`; 60 s; output
  clipped at 6 KB). Its `run_command` refused grep-like commands, and the
  system instruction gained one sentence telling the model to write a script
  for anything that needs more than two searches or reads.

## Runs

| run | requests | tool calls | grep-like | total tokens | cost (USD) | wall (s) | grade |
|---|--:|--:|--:|--:|--:|--:|---|
| default-t1-r1 | 7 | 25 | 2 | 143,334 | 0.268 | 277 | pass |
| default-t1-r2 | 10 | 25 | 3 | 165,566 | 0.302 | 225 | pass |
| full-t1-r1 | 7 | 25 | 2 | 134,379 | 0.124 | 45 | pass |
| full-t1-r2 | 7 | 22 | 2 | 104,906 | 0.102 | 48 | pass |
| codemode-t1-r1 | 8 | 7 | 0 | 110,023 | 0.199 | 200 | pass |
| codemode-t1-r2 | 8 | 7 | 0 | 101,125 | 0.150 | 235 | pass |
| default-t2-r1 | 14 | 30 | 9 | 308,182 | 0.192 | 91 | pass |
| default-t2-r2 | 10 | 29 | 7 | 184,306 | 0.267 | 300 | **timed out, no answer** |
| full-t2-r1 | 7 | 46 | 2 | 178,177 | 0.323 | 237 | pass |
| full-t2-r2 | 12 | 41 | 19 | 425,882 | 0.263 | 74 | pass |
| codemode-t2-r1 | 13 | 12 | 0 | 270,105 | 0.206 | 76 | pass |
| codemode-t2-r2 | 7 | 7 | 0 | 101,940 | 0.178 | 300 | **timed out, no answer** |

"Grep-like" counts the search tools plus shell commands that run grep, rg, ag,
ack, `git grep` or find; the record's `definitions` give every column.

## Result

- 10 of 10 finished answers were exactly right, in every arm. 2 of the 12
  runs timed out with no answer: default-t2-r2 and codemode-t2-r2. The
  transcripts showed both timeouts spent waiting on the model, and no script
  running longer than 0.2 s; the record holds neither number (see Not done).
- The codemode arm searched only through scripts in 4 of 4 runs: it made no
  grep-like call. That is partly relabelling. 5 of its 31 scripts called
  `ws.search`, a per-line regex search (15 searches in all), and 22 of the 31
  used `ast`.
- Tool results returned to the model were smaller in the codemode arm: on T1,
  24-32 KB against 32-57 KB (`full`) and 57-60 KB (`default`).
- Model requests did not drop, and dollar cost was not lower than `full` on T1
  ($0.150-0.199 against $0.102-0.124); the arms do not control for caching.

## Criteria

| criterion | result | basis |
|---|---|---|
| 1. Correctness | **undetermined** | T1: 2 of 2 in every arm. T2, finished runs only: a tie. If a timeout counts as a failure, codemode scores 1 of 2 on T2 against 2 of 2 for `full`, and the criterion fails. |
| 2. ctx_code use, fewer grep-like calls | holds | Used in 4 of 4 runs. Grep-like calls per run on T1 / T2: 0 (1.5 / 6 counting `ws.search`), against 2.5 / 8 (default) and 2 / 10.5 (full). |
| 3. Tokens | holds | T1 mean 105.6k against 154.4k (default). T2 finished runs 270.1k against 308.2k, n = 1 each. |
| 4. Validity | **fails** | The codemode arm also changed the system instruction, a difference beyond the tool surface, so the run cannot say what caused the shift. |

Criterion 4 fails and criterion 1 is undetermined, so by the rule written
before the run the tool was not landed as measured. The ctx-agy `code`
profile ships opt-in, not as the default, and differs from the prototype: the
advice is in the `ctx_code` docstring only, scripts run in a subprocess, and
`ws` follows ctx's file rules
([ctx-agy README](../contrib/ctx-agy/README.md#the-code-profile-opt-in)).

The fixture cannot separate the arms on correctness: a careful grep-and-view
pass gets T1 right, as all four default and full T1 runs did. A task where
grep is not enough is needed before correctness can be compared.
