# When can a coding agent start a new session?

Date: 2026-12-27. Models: `gemini-decision-2` as the judge, `gemini-3.5-flash-lite` as
the agent, both live. Total API cost: about $10, from token counts and list prices; one
early agent batch that hit the rate limit is not in it. Harness, data and every answer:
[`session_switch/`](session_switch/).

**Short answer: carry over what was said, and a wrong switch costs little.** In 48 small
agent tasks per arm, a new session that started with the old session's messages passed 47.
Staying passed 48, and a new session with nothing passed 24. In long sessions that still
holds for what was *said*. What was only *found* in command output gets lost, and there
passages picked by a decision model did best: 30 of 30 planted needs, at a fifth of the cost
of staying.

A decision model can also tell fairly well whether a session is still needed, but not
well enough to switch on its own. ctx now has an opt-in log that measures it on your work.

| Part | What it asks |
|---|---|
| [Agent test](#agent-test-what-a-wrong-switch-costs) | What does it cost to switch when the session was needed? |
| [Long sessions](#long-sessions-what-is-found-is-lost-first) | Does that hold after 26 requests? |
| [Round two](#round-two-better-questions-fresh-repositories) | How well can a model tell, at best? |
| [Round one](#round-one) | The first measurement |

## Agent test: what a wrong switch costs

An agent with one shell tool, no network, works through session A in a small Python
project (about 31K tokens at the end). The project is then copied once per arm, each copy
gets the same next request, and a hidden test grades the files. 16 scenarios, 3 runs each.

| Next session starts with | Session was needed (36) | Not needed (12) | Mean cost of the task |
|---|---:|---:|---:|
| Everything (stay) | 36 | 12 | $0.0053 |
| Nothing (cold) | 12 | 12 | $0.0155 |
| A card: requests cut to 120 characters, changed files, and a ctx handle to search | 29 | 12 | $0.0087 |
| The card and what was said (last 6,000 characters, no tool output) | 35 | 12 | $0.0041 |
| The card and passages the decision model picked | 36 | 11 | $0.0030 |

What the request needed decides which of these work:

| Needed | Stay | Cold | Card | Said | Picked |
|---|---:|---:|---:|---:|---:|
| Something told in chat ("the format we settled on") | 12/12 | 0/12 | 7/12 | 12/12 | 12/12 |
| Tool output whose file is gone | 6/6 | 0/6 | 4/6 | 5/6 | 6/6 |
| A standing rule the request does not mention | 9/9 | 3/9 | 9/9 | 9/9 | 9/9 |
| Work that is in the repository | 9/9 | 9/9 | 9/9 | 9/9 | 9/9 |

- **Being able to look things up is not enough.** In 26 of the 36 card runs the agent
  never searched the stored session. Four of those failures delivered a made-up answer
  with no hint that anything was missing.
- **A cold start was the dearest arm**, not the cheapest: the agent spent requests
  hunting for what it lacked, and 7 of 48 runs hit the limit of 25 requests.
- **In sessions this short, picking is not shown to be worth it.** It beat plain messages only
  on tool output, 6 to 5. Its one failure was on a task that needed nothing carried.

Limits: we wrote the scenarios; the agent is one small model; the sessions are two or three
messages long, so everything said fitted in 6,000 characters. In a long session it would
not, which the next test covers. The card's pass on standing rules is partly
luck: the rules stood in the first 120 characters. Costs cover the next task only.

## Long sessions: what is found is lost first

The same agent worked through three sessions of 26 requests, which ended at 89K to 140K
tokens. Ten needs were planted in each, at different points, two of them decisions that
were later changed. Each need, and two requests that need nothing, was then asked from a
copy of the finished session. "Said, all" is about 9,000 characters. The handoff note is written
by the agent's model at the end, before it knows the next request, as compaction does.

| Next session starts with | Planted needs (30) | Needs nothing (6) | Mean cost, planted needs |
|---|---:|---:|---:|
| Everything (stay) | 29 | 6 | $0.0234 |
| Nothing (cold) | 6 | 6 | $0.0345 |
| The card and the last 6,000 characters said | 19 | 6 | $0.0154 |
| The card and everything said | 26 | 6 | $0.0117 |
| The card and a handoff note | 27 | 6 | $0.0129 |
| The card and passages the decision model picked | 30 | 6 | $0.0049 |

| Needed | Stay | Cold | Last 6,000 | Said, all | Note | Picked |
|---|---:|---:|---:|---:|---:|---:|
| Told in chat | 9/9 | 0/9 | 3/9 | 8/9 | 9/9 | 9/9 |
| Standing rule | 9/9 | 5/9 | 7/9 | 9/9 | 9/9 | 9/9 |
| Decision changed later | 6/6 | 1/6 | 5/6 | 6/6 | 6/6 | 6/6 |
| Found in tool output | 5/6 | 0/6 | 4/6 | 3/6 | 3/6 | 6/6 |

- **For what was said, everything said, the note and the picked passages work alike**: 23, 24
  and 24 of 24. Nobody was caught out by the changed decisions.
- **They differ on what was only found.** Two of the three notes leave out the one bad line
  the agent had seen in a deleted log. The picker reads the whole transcript with the request
  in hand, so it finds such lines.
- **Cutting to the newest text is the wrong way to save space.** It passed 4 of 13 needs met in
  the first nine requests.
- **Is picking really better than a note?** Likely, not proven. A repeat of the three closest
  arms gave picked 28 of 28, the note 25 of 27 and everything said 27 of 28. Over both runs
  picked won all 5 cases where it and the note differed (sign test p = 0.06), and those all
  come from the same six tool-output needs.

### What ctx carries

Claude Code's `/clear` now opens the new session with the old requests and closing replies, cut
to 9,000 characters. That exact text, run after the other arms had been read, passed 28 of 30
planted needs and 6 of 6 unrelated requests: 24 of 24 for what was said and 4 of 6 for what was
only found. Mean cost on planted needs was $0.0113.

Limits: three sessions, one small model, needs we wrote and planted. The repeat stopped at the
spend cap, 13 runs short, so slow runs may be missing from it. Picking costs about $0.0024 and
sends the transcript, without lines still in the repository, to the decision model. That is
far more than ctx's log sends.

## Round two: better questions, fresh repositories

737 boundaries from the five repositories of round one served for choosing. The results are on
445 from four repositories not used before (aiplex, synthetic-foundry, adk-fluent, dstack).
Labels as in round one, requests in chat form. Cuts were set for 5% wrong drops on the first group.

| Signal | AUC (95% interval) | Free sessions dropped | Needed ones wrongly dropped |
|---|---|---:|---:|
| Files question, with 12 other files that match the request | 0.84 (0.80 to 0.87) | 89 of 261 | 10 of 184 |
| **Files question, as ctx sends it** | 0.83 (0.79 to 0.87) | 85 of 261 | 7 of 184 |
| All nine signals combined | 0.85 (0.81 to 0.88) | 97 of 261 | 8 of 184 |
| Search and history only, no model | 0.75 (0.70 to 0.79) | 85 of 261 | 15 of 184 |

- The files question: "Will the code change for the new request touch at least one of the
  files touched in this session?" It also sees what each earlier commit did.
- **The cut now carries over**: 4% wrong drops where 5% was allowed (round one: 9%).
- Combining signals, showing rival files and asking file by file added little or nothing,
  so ctx sends the simple form. That form was scored after we had seen the other rows.

**But files are not the whole need.** On the 16 agent scenarios the files question scores
an AUC of 0.40, worse than guessing: "use the format we agreed" touches no old file. Asked
"Does doing the new request correctly depend on something said, decided or found earlier in
this session?", the model separated all 16, and all 40 hand-written cases. We wrote both
sets, so read that as "it can see this", not as a rate. On commits, where the label is
about files, that question alone gets 0.68,
and the higher of the two gets 0.80. ctx's log asks both and keeps the higher: it gives up a little
ranking on files to see needs that files do not show.

## What ctx does now

`[decider] sessions = "shadow"` logs both answers at each Claude Code prompt and tells
nobody; `ctx decide --session-report` compares them with what the agent did next
([configuration](../docs/CONFIGURATION.md#shadow-log-would-a-new-session-have-done)).
ctx does not advise a new session. When you type `/clear` it carries over what was said ([below](#what-ctx-carries)).

## Next

1. Offer picked passages as an opt-in on top, for what was found and not said.
2. Advise a new session only once the price check says it pays and the log has enough outcomes.

# Round one

It asked one question of 277 boundaries: can a decision model tell when a session is no
longer needed? Yes, clearly better than matching words. API cost: about $0.23.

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
- The larger `gemini-3.8-flash` was asked only the 40 hand-written cases, since
  the full set would cost over $1. Its scores are in `answers.jsonl` but not in the tables.

## Reproduce

```bash
cd evals/session_switch
python session_switch.py score      # free: recomputes results.json from the recorded answers
python session_switch.py build dev:NAME:PATH:REF:200 test:NAME:PATH:REF:100   # your own repositories
python session_switch.py rewrite && python session_switch.py ask              # needs GEMINI_API_KEY
python contrast.py score --fresh   # free: round two
python live.py score               # free: the agent test
python long.py score               # free: long sessions
python live.py run --reps 3        # runs agents: needs GEMINI_API_KEY and Linux namespaces
```

`rewrite` and `ask` send the commit subjects and file names to the Gemini API, and each
stops at `--max-usd` (0.25 by default). They do not redact: use public history.
