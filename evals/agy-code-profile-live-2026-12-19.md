# ctx-agy launcher: live check of the policy and the code profile

Written 2026-12-19.

Evidence: live, 2026-12-19. google-antigravity 0.1.24 SDK, model
`gemini-4-hydrogen`, ctx from straitjacket `7be3f50` (the ctx_code pull
request before its final review fixes). The launcher was written by
`ctx.agysdk._write_launcher()`, the code `ctx wrap antigravity-sdk` runs, so
it loaded ctx and `contrib/ctx-agy/ctx_agy.py` from that commit under the
SDK's own interpreter with `-I`. Four runs, each in a fresh workspace and a
throwaway ctx state directory.

- Record: [`agy-code-profile-live-2026-12-19.json`](agy-code-profile-live-2026-12-19.json).
  Per run it holds the flags, the prompt, the wall time, the exit status, the
  `--json` usage record and the final answer (workspace paths replaced by
  `<ws>`), and every `ctx_code` script of the code-profile run.
- Replay: `python evals/agy_code_profile.py --live`. It regenerates the T1
  fixture with [`agy_code_fixture.py`](agy_code_fixture.py) (seed 20261218),
  re-grades the code-profile answer with
  [`agy_code_graders.py`](agy_code_graders.py), recounts the scripts and checks
  each run's policy label and exit status; it exits 1 if any of those differs
  from this page. `tests/test_agy_code_profile_receipt.py` runs it.

Not done: one run per case and no comparison. The code-profile run is not
evidence that the profile beats grep; the pre-registered comparison is
[`agy-code-profile-2026-12-18.md`](agy-code-profile-2026-12-18.md), and its
criteria were not met. The fixes made after `7be3f50` (the native-tool
allowlist, the q.pipe note, the ws path spellings) were not run live.

## Runs

| run | flags | expected | result | wall (s) |
|---|---|---|---|--:|
| r1 | default profile | the worker starts; `run_command` is refused and the model sees why | started; the model quoted the refusal ("this print-mode run was started without --approve-commands"); policy `confirm-commands` | 9 |
| r2 | `--approve-commands` | the command runs | printed 42; policy `approve-commands` | 27 |
| r3 | `--tool-profile code --approve-commands`, task T1 | an answer graded against the fixture | `P=1.00 R=1.00 counts=ok`: all 14 call sites, none extra; 7 `ctx_code` scripts, 2 of them parsing with `ast` and 2 calling `ws.search` | 47 |
| r4 | `--tool-profile code`, no approval | the launcher refuses before the agent starts | exit 2, "--tool-profile code needs --approve-commands" | 0 |

r1 and r2 ran in the workspace of the Antigravity setup test; their prompt
asked the model to run `python3 -c "print(6*7)"` with `run_command` and to
quote any refusal word for word. Before this change neither could start:
google-antigravity 0.1.24 refused the agent ("Write tools or MCP servers are
enabled without a safety policy") before any model call.

No output contained the API key: every saved file was checked for its prefix.
