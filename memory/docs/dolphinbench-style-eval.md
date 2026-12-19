# DolphinBench-style long-horizon memory run

`benchmarks/dolphinbench_eval.py` tests whether ColdMemory still finds the right fact after months of meeting
notes in which prices, owners and deadlines keep changing. It calls no model and needs no API key, so a run costs
$0.00.

```sh
python3 benchmarks/dolphinbench_eval.py --json result.json
```

## What it builds

- With seed 7 it writes 240 dated session notes (one per day) about 60 vendors and 48 people. Vendors come in
  near-duplicate pairs, such as Alden Payroll and Alder Payroll, and every note also has off-topic chatter.
- Each vendor has a price, an owner and a migration deadline. Most of these change 1 to 3 times, with varied
  wording. Some changes are only a restatement in a later note, with no word like "update". Some people also
  change teams.
- 357 tasks are built from those timelines. No answer is written by hand.

| Family | Tasks | Asks | Correct when |
|---|---|---|---|
| recall | 63 | a fact that never changed | the first quote naming the vendor and topic holds the value |
| update | 117 | a fact that changed | the first such quote holds the newest value |
| stale | 117 | "Is it still <old value>?" | the first such quote holds the newest value and no quote shows only an old one |
| multihop | 60 | the team of the vendor's current owner | the owner line is shown and the first team line for that person is the current team |

**Stale bleed** is the share of tasks about changed facts where a quote shows an old value without the new one.
**Flagged** is the share where the answer calls out of date the exact note that first stated a replaced value of that fact.

## Results, 2026-12-16

Both runs used a Linux VM and the same seed. "Before" is `main` at b3ff549 with only the benchmark added. "After"
adds the three fixes below.

| Measure | Before | After |
|---|---|---|
| Overall accuracy (357 tasks) | 35.3% | 65.5% |
| recall | 47.6% | 90.5% |
| update | 53.8% | 77.8% |
| stale | 25.6% | 70.9% |
| multihop | 5.0% | 5.0% |
| Stale bleed (lower is better) | 53.6% | 16.9% |
| Older note flagged as out of date | 54.8% | 80.2% |
| Near-duplicate confusion (lower is better) | 2.0% | 0.6% |
| Latency per query, p50 / p95 | 13.3 / 18.7 ms | 19.2 / 31.7 ms |
| Evidence tokens per query (mean) | 170.7 | 169.7 |
| API cost | $0.00 | $0.00 |

Latency covers the whole real MCP `memory_ask` round trip to a local server process. It moves with the shared
host's load: an earlier pair of runs gave 22.8 / 32.4 ms before and 18.3 / 31.8 ms after. These runs do not show
a clear latency change either way. On one machine, repeat runs give the same scores. Scores can move by about one point between machines, because the temporary folder's
path length changes how much of each quote fits in the 180-word answer.

## What the fixes changed

1. **Meeting notes with look-alike titles no longer hide each other.** "Session 37: retro" and "Session 48:
   retro" share title words, so one was treated as an older version of the other, even when they were about
   different vendors. When the shared title words are not words from the question, the two quoted lines decide.
   They must share most of their words and must not put different plain words in the same spot, as in "standard
   plan" and "premium plan". A word the question asks about that only one title has, and neither line says, keeps
   the notes apart. When the lines differ in more than a name, any name the question asks about must be in both;
   when only a name differs, the name is the changed value, so "Is Alice Smith still responsible?" still shows the
   newer Bob Jones note. Linked notes keep their existing, stricter title rule.
2. **Newer dated notes now replace older ones even when titles differ.** Before, a note's title decided its
   topic. "Session 25: account check-in" and "Session 198: vendor review" were never compared, so an old price
   kept showing first. Dated notes are now also compared line by line, under the same rule. They must also name
   one thing in common.
3. **A name in the question outranks generic words.** In "By what date must Gannet Logistics finish its
   migration?", notes that shared "must" and "finish" ranked above the only note naming Gannet Logistics. Words of
   a capitalized name in the question now count twice.

## Known gaps

- **Multihop stays at 5%.** ColdMemory finds the owner, but it does not run a second search for that person's
  team. Fixing this needs a real two-step lookup, not another ranking tweak.
- **Recall misses that remain are wording gaps.** For example, "finish its migration" does not match "migration
  deadline". There are no meaning-based matches without an embedding backend.
- **Scoring reads the evidence, not a model's answer.** It checks what ColdMemory puts in front of a model. It
  does not check what a model would then reply.
