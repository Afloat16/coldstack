# Multi-note benchmark

200 questions whose answer is spread over two to four notes that do not link to each other, such as
"Acme is on Plan Pro" in one note, "Plan Pro includes a 24-hour SLA" in another and "Plan Pro: never offer a discount"
in a third. One command, no model, no network, no cost:

```sh
python3 benchmarks/multihop_reasoning/run.py            # all 200
python3 benchmarks/multihop_reasoning/run.py --split dev --show
COLDMEMORY_UNDER_TEST=/path/to/other/checkout python3 benchmarks/multihop_reasoning/run.py
```

Four packs in `packs.json` each make one vault: agency retainers and engineering services (`dev`, used while
building), agency media and engineering platform (`heldout`, different names, wording and note shapes). Each pack gets
25 unrelated notes. Every question goes through `memory_ask` at the default 180 words.

| Category | Per split | What it asks |
|---|---:|---|
| `two_hop` | 30 | thing → its plan, database or cluster → that one's facts and rules |
| `three_hop` | 26 | project or repo → the team on it → the team's lead → the lead's rules |
| `updated` | 24 | the same, after a link in the middle changed. Four shapes: a later dated log entry, a dated bullet in the same note, a `superseded_by` note, a restatement with no change words |
| `trap` | 20 | no link written down, a link that was ended, a plan with no such rule, or a name no note has |

Links are written as plain sentences in a note of their own, in the thing's own note, or as one bullet among others in
a dated meeting log. One in five questions is all lowercase.

## What counts

- **Passed**: every needed line is quoted as current, the answer does not open with a no-match or weak-match line, and
  no out-of-date line is shown as current. A trap passes when the answer opens with a no-match or weak-match line, or
  shows nothing it should not.
- **Old answer shown**: an out-of-date line, or the fact that belongs to the old link, is quoted as current.
- **All evidence**: every needed line is quoted, whatever else is shown.
- Each vault is built in `/tmp/mh-XXXXXXXX`. Quoted paths count toward the word limit, so a longer folder would
  leave less room for quotes and change the score.
- Times are the whole `memory_ask` call in one process on a shared 8-CPU test host.

## Results, 2026-12-16

Seed 20261216, all 200 questions in one run with `offload` on a shared test host. "Before" is `main` at `b3ff549`.

| | dev before | dev after | heldout before | heldout first run | heldout after |
|---|---:|---:|---:|---:|---:|
| Passed | 22/100 | **88/100** | 20/100 | 65/100 | **78/100** |
| two_hop | 3/30 | 25/30 | 0/30 | 13/30 | 18/30 |
| three_hop | 0/26 | 23/26 | 0/26 | 23/26 | 26/26 |
| updated | 0/24 | 21/24 | 0/24 | 13/24 | 18/24 |
| trap | 19/20 | 19/20 | 20/20 | 16/20 | 16/20 |
| All evidence | 8/80 | 70/80 | 7/80 | 55/80 | 66/80 |
| Old answer shown | 27/100 | 6/100 | 26/100 | 13/100 | 9/100 |
| p50 / p95 / max time | 8 / 15 / 17 ms | 15 / 22 / 27 ms | 7 / 13 / 18 ms | 17 / 28 / 35 ms | 20 / 30 / 39 ms |

All 200: 42 passed before, 166 after; old answer shown 53 before, 15 after. The new search visits at most 24 notes
per question, so answers do not depend on machine speed. The slowest answer took 39 ms; on a busy host (load 26 on
40 threads) one took 61 ms.

The heldout split was never used to choose a change. "First run" is its score the first time the new code met it; the
later fixes came from dev failures and from the unit cases in `tests/test_deep_multihop.py`. The first 38 of those cases
were written before any change (9 passed on `b3ff549`, 33 on the first run of the new code). Twelve more were written
after the last fix and before they were run; all 12 passed on their first run.

## Known misses

- Different words for one idea are not bridged: "price" never finds "costs $499 a month", "retention" never finds
  "keeps snapshots". These questions get the link and some facts, but not all of them.
- A team lead who changed without a date or change wording ("X heads the squad", later "the squad is led by Y") can
  still be shown as current, because nothing says which statement is newer.
- Four traps on the heldout split show a fact as current: a link that was ended in a way the code does not read as ended.
