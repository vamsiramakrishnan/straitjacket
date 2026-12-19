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
criteria were not met. The fixes made after `7be3f50` were run live only as
far as the second check below exercises them: it ran the launcher, both
policies and the code profile, not each fix on its own.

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

## Second check, at the pull request's head

Evidence: live, 2026-12-19, same SDK and model, same launcher path, from
straitjacket `8d85758` (the integrated pull request) for r1, r2, r3a, r4 and
r5, and `477edfc` (that commit plus the `--timeout` fix) for r3 and r6.
Record: [`agy-code-profile-live-2026-12-19-second.json`](agy-code-profile-live-2026-12-19-second.json),
which names each run's commit; `python evals/agy_code_profile.py --live`
replays it with the first.

| run | commit | flags | result | wall (s) |
|---|---|---|---|--:|
| r1 | `8d85758` | default profile | started; the model quoted the refusal; policy `confirm-commands` | 109 |
| r2 | `8d85758` | `--approve-commands` | printed 42; policy `approve-commands` | 228 |
| r3a | `8d85758` | `--tool-profile code --approve-commands --timeout 300`, task T1 | no answer: the runner's own 420 s limit killed it (exit 124), because `--timeout` bounded only the send, not the streamed turn | 420 |
| r3 | `477edfc` | `--tool-profile code --approve-commands --timeout 900`, task T1 | `P=1.00 R=1.00 counts=ok`: all 14 call sites, none extra; 7 `ctx_code` scripts, 3 of them parsing with `ast` and 2 calling `ws.search`; 145,584 tokens; three HTTP 503 retries from the model provider | 823 |
| r4 | `8d85758` | `--tool-profile code`, no approval | exit 2, "--tool-profile code needs --approve-commands" | 0 |
| r5 | `8d85758` | `--tool-profile code --approve-commands --no-contain` | exit 2, "cannot be combined with --no-contain" | 0 |
| r6 | `477edfc` | `--tool-profile code --approve-commands --timeout 40`, task T1 | stopped at the limit: `timed_out` true, exit 1, no answer | 41 |

The wall times are several times the first check's (r3: 823 s against 47
s); the model provider answered with HTTP 503 ("high demand") during r3, and
scripts came 68 to 87 s apart, with one gap of 255 s. They measure that
afternoon's provider, not ctx. No output contained the API key.

Not done: no decision of ctx's shell hook ran live on any host. Both live
checks ran the SDK worker, which does not run those decisions. It does
call the wrapper unwrapping the hook uses (`gate_policy.unwrap_argv`,
which the pull request extends to take off `time -p`): `run_command` uses
it to recognise re-runs, and `run_command` and `ctx_code` use it to size
inline output. Neither record holds a command with a wrapper for it to take
off: in each check r2's prompt asked `run_command` to run exactly
`python3 -c "print(6*7)"` (it printed 42, and the second check's answer
quotes the line), and `ctx_code` ran each r3 script as `python3 -I -`.
Unwrapping leaves both as they are with 1.9.0's code and with each commit
named above.
