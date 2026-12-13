# Straitjacket

**Cut context waste. Keep the evidence.**

Straitjacket is a context sidecar for coding agents. It saves large command
outputs locally and gives your agent a short digest. Pull up the exact
failure, trace the callers of a suspect function and compare test runs
after the fix. Save a checkpoint to resume later or hand the investigation
to another agent with access to the same evidence.

In the demo, your agent previews ten lines of a 5,000-line log. A search
finds stale prices on line 2,718. Line 2,717 reveals the primary was offline.

Install `ctx-harness` and run `ctx`. Your host controls model access and approvals.

## Start in a terminal

Use Python 3.11 or later. In a project with pytest installed, try a noisy
test suite. Captured output is local plaintext, so avoid secrets.

```sh
python -m pip install ctx-harness
ctx run -- pytest -q
```

Copy your own `run:` handle from the result. Search for a failure and
adjust the line range to read its context.

```sh
ctx search run:ba3d1020ee8f#stdout AssertionError
ctx get run:ba3d1020ee8f#stdout --lines 140:180
```

[Try the offline example without pytest or a model](https://vamsiramakrishnan.github.io/straitjacket/start/getting-started/#run-the-first-capture).

## Choose what to enable

- The base install captures and searches output. By default, a stream above 64 MiB loses its middle. The digest reports the gap.
- Run `ctx setup` in your repository to configure a supported agent, then `ctx doctor` to check it. [Compare host behavior](https://vamsiramakrishnan.github.io/straitjacket/guides/host-capabilities/).
- Install `ctx-harness[full]` for optional code, graph, image and indexing dependencies. Language servers install separately.

Use `ctx gain` to estimate the output kept out of context. Judge a patch
with your tests and compare billed usage separately. Small outputs can
cost more to wrap. [Review the measurements](https://github.com/vamsiramakrishnan/straitjacket#what-the-measurements-show).
