# The short digest layout, 2026-12-28

Question: `[budgets] digest_layout = "compact"` words a digest more briefly than
the stored text. Does a model still find the answer?

Script: [`digest_layout_eval.py`](digest_layout_eval.py). Each task gives a model
one digest and one question, and lets it run up to four `ctx get` or `ctx search`
calls. Answers are checked by substring.

| Model | Tasks | Full: right | Compact: right | Full: input tokens | Compact: input tokens |
|---|---|---:|---:|---:|---:|
| gemini-3.5-flash-lite | 10 diagnose × 5 | 45/50 | 45/50 | 46,138 | 36,595 |
| gemini-3.5-flash-lite | 6 fetch × 5 | 30/30 | 30/30 | 94,858 | 52,280 |
| gemini-3.6-flash | 10 diagnose × 2 | 20/20 | 20/20 | 28,314 | 23,664 |
| gemini-3.6-flash | 6 fetch × 2 | 12/12 | 12/12 | 26,104 | 15,142 |
| Total | | 107/112 | 107/112 | 195,414 | 127,681 |

- The 16 digests alone: 8,967 tokens full, 7,224 compact (o200k), 19% fewer. On
  26 digests of other commands (git, pytest, grep, find, pip and the like) it was
  14,936 against 11,762, 21% fewer; that set's script is not kept here.
- Wording changed answers. One fetch task asks for the last of 131 like lines,
  of which the digest quotes the first. When the line below the quote began
  `all ×131:`, and a re-run's banner said `full evidence inline`, the small model
  answered with the quoted line every time (0 of 24). It now reads `the other 130
  are not all shown:`, and the banner says `still not everything` when lines were
  left out: 18 of 24, and 20 of 24 in the full layout, up from 5. That task was
  tuned on, so its result above is not independent evidence.

Not shown here: other model families, sessions of many turns, or a coding
benchmark. Samples are small; a difference of a few answers would not show.
