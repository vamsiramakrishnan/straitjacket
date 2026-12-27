# Can a decision model tell when a session is no longer needed?

Date: 2026-12-27. Model: `gemini-decision-2`, live. Total API cost: about $0.23
(from token counts and list prices). Harness, data and every answer:
[`session_switch/`](session_switch/).

**Short answer: yes, clearly better than matching words, but not well enough to
switch on its own.** It is good enough to test as advice in shadow mode.
Nothing in ctx changed; this is an offline test of one judgement.

## The question

A new session saves tokens when the next request does not need the old one's
context. Prices and cache state are arithmetic. What code cannot compute is
whether the next request needs that context, so that is all the model is asked.

## The data

| Set | Boundaries | Needed the session | Used for |
|---|---:|---:|---|
| straitjacket history | 200 | 115 | choosing the question and the cut |
| anvil, gemini-rs, decflow, linchpin history | 277 | 139 | the results |
| Hand-written requests ("it still happens on safari") | 40 | 20 | a check on vague wording |

For the git sets, three commits in a row stand for the session and the fourth
for the next request. The session was **needed** when the fourth commit changed a
code file that the three had touched. Each request was asked in two forms: the commit
subject, and a casual chat message that `gemini-3.5-flash-lite` wrote from it
without being told the label.

## Results on the four unseen repositories

AUC is the chance that a needed session scores above one that was not (0.5 is
guessing). The cut was fixed on straitjacket so that at most 5% of needed
sessions there would be dropped.

| Judge | Form | AUC (95% interval) | Free sessions it would drop | Needed sessions it would wrongly drop |
|---|---|---|---:|---:|
| Decision model | chat | 0.80 (0.75 to 0.85) | 67 of 138 | 13 of 139 |
| Decision model | subject | 0.83 (0.78 to 0.88) | 62 of 138 | 10 of 139 |
| Small general model (`gemini-3.5-flash-lite`) | chat | 0.73 (0.67 to 0.79) | 21 of 138 | 5 of 139 |
| Word matching | chat | 0.57 (0.50 to 0.64) | 0 of 138 | 0 of 139 |
| Word matching | subject | 0.59 (0.53 to 0.66) | 0 of 138 | 0 of 139 |

- The decision model's lead over word matching in chat form is 0.17 to 0.30 AUC (95% interval).
- **The cut did not carry over exactly.** Set for 5% wrong drops, it gave 9% in
  chat form and 7% on subjects.
- By repository, chat AUC runs from 0.73 (decflow) to 0.87 (linchpin).
- Of the 13 wrong drops in chat form, 9 shared one file with the session.
- Word matching never fires at this cut: more than 5% of the needed requests
  share no word at all with their session.
- The decision model's median answer took 0.12 s and cost about $0.00005.

**The best question was the concrete one.** "Will the engineer have to read or
change any of the files already touched?" beat "how does this relate to the
session?" (0.80 against 0.74, chat) and "would someone without this session lack
something?" (0.56). The label is about files, which favours the first.

On the 40 hand-written requests the decision model made no mistake (AUC 1.0).
Read that as "it handles vague wording", not as a rate: we wrote both the cases and the
labels, and they are clear-cut. Word matching scored 0.39 there, since several cases
were written to defeat it.

## What it would save, under assumptions

Mean tokens saved per boundary against always staying, in units of one token
read from cache. **Assumed, not measured:** 20K tokens carried over, 10K re-read per
shared file, a warm cache, and a write that costs 25 reads. Forgetting costs nothing here.

| Transcript, later requests | Always new | Decision model | Always the right label |
|---|---:|---:|---:|
| 50K, 10 | -475K | -81K | -100K |
| 50K, 30 | -33K | +80K | +199K |
| 150K, 10 | +490K | +208K | +399K |
| 150K, 30 | +2,914K | +946K | +1,694K |

- **Price has to be checked first.** With a 50K transcript and 10 requests to go,
  a new session loses tokens even when the old one is not needed.
- **With a long transcript, tokens alone say "always new",** related or not. So
  the model does not find the saving there. It protects against losing what
  the session knew, a cost this test does not measure.

## Limits

- Commits are not chat sessions. Shared files stand in for needed context: a
  request can need a decision made in chat and share no file, or share a
  registry file and need nothing.
- All five repositories belong to one owner, and many commits were written by coding agents.
- The chat messages are generated, and politer and more complete than real ones.
- No agent ran, so nothing here shows task success or real cost after a switch.
- The larger `gemini-3.8-flash` was asked only the 40 hand-written cases, since
  the full set would cost over $1. Its scores are in `answers.jsonl` but not in the tables.

## Next

Ask this one question in `[decider]` shadow mode at real prompts, after the price
check, and log what it would have advised. Turn advice on only if replayed
sessions cost less and solve as many tasks.

## Reproduce

```bash
cd evals/session_switch
python session_switch.py score      # free: recomputes results.json from the recorded answers
python session_switch.py build dev:NAME:PATH:REF:200 test:NAME:PATH:REF:100   # your own repositories
python session_switch.py rewrite && python session_switch.py ask              # needs GEMINI_API_KEY
```

`rewrite` and `ask` send the commit subjects and file names to the Gemini API, and each
stops at `--max-usd` (0.25 by default). They do not redact: use public history.
