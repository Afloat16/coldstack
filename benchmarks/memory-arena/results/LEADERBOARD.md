# Memory Arena v1 leaderboard

Measured on this machine on 2026-12-16T21:44:19+00:00 (Python 3.14.4, Linux x86_64, 8 CPUs). Every number below came from running the systems here. No model was called and no money was spent.

## 1. Past chat and note recall

| Measure | ColdMemory | Plain Markdown full dump | Naive BM25 RAG |
| --- | --- | --- | --- |
| Facts found (%) | 100 | 100 | 100 |
| Current rule kept after a context compaction (%) | 89.78 | 24.35 | 24.35 |
| All after-compaction rule questions passed (%) | 90.6 | 22.4 | 22.4 |

## 2. Decisions and dropped rules

| Measure | ColdMemory | Plain Markdown full dump | Naive BM25 RAG |
| --- | --- | --- | --- |
| Current rule shown, warm (%) | 95 | 100 | 100 |
| Any old or dropped rule shown, warm (%) | 0 | 100 | 100 |
| Any old or dropped rule shown after a compaction (%) | 0 | 77.6 | 77.6 |
| Dropped rule kept out after a compaction (%) | 100 | 0 | 0 |

## 3. Source trail and zero made-up sources

| Measure | ColdMemory | Plain Markdown full dump | Naive BM25 RAG |
| --- | --- | --- | --- |
| file:line sources that match the disk (%) | 100 | n/a | 99.71 |
| Deleted file gone on the next turn (%) | 100 | 100 | 0 |
| No look-alike fact from another project (%) | 20 | 0 | 0 |
| Made-up sources for never-written facts | 0 | 0 | 0 |

## 4. Speed, size and cost

| Measure | ColdMemory | Plain Markdown full dump | Naive BM25 RAG |
| --- | --- | --- | --- |
| Tool list tokens loaded once | 692 | 0 | 0 |
| Tokens added per turn, mean | 482.4 | 17,417 | 3,748.9 |
| Tokens added per turn, max | 579 | 30,285 | 4,010 |
| Token growth, last 50 compactions vs first 50 | 1.07 | 18.8 | 2.59 |
| Warm answer time p50 (ms) | 29.22 | 68.87 | 1.62 |
| Warm answer time p95 (ms) | 69.47 | 105.05 | 4.66 |
| Warm answer time p99 (ms) | 136.79 | 137.7 | 5.65 |
| Cold answer time p50 (ms) | 275.71 | 132.67 | 240.82 |
| Cold answer time p95 (ms) | 354.98 | 184.31 | 313.55 |
| Cold answer time p99 (ms) | 403.46 | 221.78 | 326.91 |
| After-compaction answer time drift, last 50 vs first 50 | 0.62 | 18.23 | 10.81 |
| New rule findable after (ms), p50 | 103.36 | 72.95 | 97.34 |
| New rule findable after (ms), max | 1,267.37 | 92.06 | 104.66 |
| Money spent on this run ($) | 0 | 0 | 0 |
| Model input cost of added tokens per 10,000 turns ($) | 19.29 | 696.68 | 149.96 |

## Run notes

- ColdMemory: new rules never found within 20 tries: 0. Cold and warm answers scored the same on 50/50 cold runs.
- Plain Markdown full dump: new rules never found within 20 tries: 0. Cold and warm answers scored the same on 50/50 cold runs.
- Naive BM25 RAG: new rules never found within 20 tries: 0. Cold and warm answers scored the same on 50/50 cold runs.

## How it works

- The test is the `memory-arena-v1` spec: 484 events over 180 days. 25 rules (18 replacements, 5 dropped), 436 Markdown note writes across 432 files, including stale pages that still quote old rules and look-alike facts from other projects, and 500 context compactions.
- Each probe is scored on the text a memory system puts in front of the model. A probe passes when the current fact is there and no old, dropped, deleted or look-alike fact is. For rule questions, showing any rule that was replaced or dropped by then counts, not only the one asked about.
- Warm rule questions go to a system already loaded. After-compaction questions get what the model would see on its first question after a context compaction.
- ColdMemory runs live: rules go into its decision ledger, its watcher pass builds live cards and the cold archive, and its card router answers rule questions. Note questions get its memory_ask tool answer, which reads the disk on every call and includes the rule packet. Each compaction is one session run through the real hooks, each its own `coldmemory hook` process sharing one session state: an earlier prompt, then PreCompact, PostCompact and SessionStart(compact), then the probe prompt. The answer is what the last three inject. Capture is off, so no prompt or transcript is saved and PreCompact has nothing to keep; there is no real chat transcript. Cold answers run the real hook too.
- After-compaction rule questions are reported three ways: current rule kept (the probes whose rule is still live), dropped rule kept out (the probes whose rule was dropped), and all questions passed. Cold and warm answers are scored with the same list of old and dropped rules.
- Plain Markdown full dump keeps rules in an append-only `decisions.md` and puts every Markdown file into every turn.
- Naive BM25 RAG is the bench v1 baseline: 1,024-character chunks, best matches packed to 4,000 tokens. It re-indexes once per simulated day and does not re-check the disk when it answers.
- Warm time is one answer from a system already loaded. Cold time is one answer from a new process. After-compaction time drift times only the system's answer, not the scoring.
- New rule findable time counts the write, any sync or index step and the first query that finds it. ColdMemory's background watcher checks for changes every 5 seconds in normal use; that wait is not included here.
- Cost per 10,000 turns uses an example input price of $4 per million tokens. Change it with `--input-price`.
- Systems whose adapter says `requires_external_llm_api` are never run or scored here.

## Reproduce

```sh
python3 benchmarks/memory-arena/run_arena.py --out arena-results
```

## Checksums (SHA-256)

- corpus.json: `6a61bf48862c0239f8a5dc86c7553d93c9f4f107ca468f0cd8179d26c0b5e0bb`
- tasks.json: `5c8e0dce812aa27171c972c64cfbb1f42095ba93f8684895cf6cb13ea7ac325a`
- runner code: `6ad5e7ef8096d1e698ef29d4c015d3d3099903b68db6c2559505451439819ec7`
- results: `ee9874310eebfffef7e2ddfcc32acfc90419e7aef8c7c951590579d753015942`

The results checksum covers every field of leaderboard.json except itself, including the environment, the time it was made and the example input price.
