# ColdMemory vs naive BM25 RAG vs raw full-context dump

Reproduce: `python3 benchmarks/vs_naive_rag/run.py --out DIR` (stdlib only, no model calls, no API key, $0).
Seed 7. Numbers below are from a Linux VM on 2026-12-16.

4 generated vaults (software engineering, agency client ops, homelab, sales pipeline), 320 notes each (1,280 notes,
about 119,513 tokens in all), spread over March to September 2026: entity profiles, dated decision notes, weekly
meeting notes, daily notes and working-agreement rule lists. 400 questions, 20 per slice per vault. Tokens are
characters / 4. Cost uses $4.00 per million input tokens (change with `--input-price`). Nothing is answered or graded
by a model: a pass means the right evidence reached the agent's prompt.

## Head-to-head

| Slice | ColdMemory | Naive BM25 top-5 | Raw full dump |
|---|---:|---:|---:|
| Exact fact recall (needle) | 80/80 | 80/80 | 80/80 |
| Updated / superseded facts | 79/80 | 26/80 | 0/80 |
| Retracted policies | 70/80 | 17/80 | 0/80 |
| Standing owner rules | 80/80 | 80/80 | 80/80 |
| Near-miss unanswerable (abstain) | 40/80 | 4/80 | 0/80 |
| **All 400** | **349/400** | **207/400** | **160/400** |

| Measure | ColdMemory | Naive BM25 top-5 | Raw full dump |
|---|---:|---:|---:|
| Stale bleed: updated facts (old value shown unmarked) | 0/80 | 54/80 | 80/80 |
| Stale bleed: retracted policies (old offer shown unmarked) | 10/80 | 63/80 | 80/80 |
| Abstained on unanswerable (said no match) | 0/80 | 0/80 | 0/80 |
| Prompt tokens per query, mean | 159 | 545 | 29,878 |
| Prompt tokens per query, p95 | 180 | 708 | 31,277 |
| Input cost per 1,000 queries | $0.64 | $2.18 | $119.51 |
| Query latency p50 (ms) | 27.0 | 1.6 | 43.7 |
| Query latency p95 (ms) | 32.4 | 2.1 | 50.5 |

| Vault | Notes | Tokens | ColdMemory build (ms) | BM25 index build (ms) |
|---|---:|---:|---:|---:|
| software-eng | 320 | 31,277 | 167 | 40 |
| agency-ops | 320 | 30,902 | 149 | 44 |
| homelab | 320 | 26,614 | 143 | 39 |
| sales-pipeline | 320 | 30,720 | 145 | 39 |

## Where BM25 beat ColdMemory, and the fix

The first run (ColdMemory from `origin/main`, same vaults and questions) lost one slice to plain BM25:

| | ColdMemory before | ColdMemory after | Naive BM25 |
|---|---:|---:|---:|
| Updated / superseded facts | 21/80 | 79/80 | 26/80 |
| Retracted policies | 35/80 | 70/80 | 17/80 |
| Near-miss unanswerable | 25/80 | 40/80 | 4/80 |
| Stale bleed, updated facts | 58/80 | 0/80 | 54/80 |
| Stale bleed, retracted policies | 45/80 | 10/80 | 63/80 |
| All 400 | 241/400 | 349/400 | 207/400 |

Root causes, all in `coldmemory/verifier.py`, none specific to this benchmark:

1. **Same-subject test used note titles only.** Two notes were compared for "one replaces the other" only when their
   titles overlapped. A newer meeting bullet ("Basalt Router: log retention changed ... 311 days") never got compared
   with the entity note ("Basalt Router", "... 26 days"), and a dated decision note titled "Ember Router on-call owner"
   was skipped because its extra title words were in the question. Worse, every "Weekly sync <date>" note looked like a
   version of every other one, so a newer meeting about a *different* service hid the older meeting that held the
   answer. Fix: when the question names something (capitalized names or numbers, the same rule `claims()` already
   uses), two notes compete only if both quotes cover exactly the same question words, including every name.
   A different qualifier ("staging" vs "production" port) is therefore never treated as a replacement.
2. **The replacing note lost its rank.** When an old note was dropped as out of date, the newer note stayed wherever
   the search had ranked it, often below the 180-word cut. Fix: the newer note takes the old note's place.
3. **Look-alike entities outranked the asked one.** A short note about "Saffron Legal" outscored a long meeting
   note holding the "Harbor Legal" retraction. Fix: in `ask`, from a 3x wider candidate pool, a look-alike (a note that
   never says a multi-word name the question asks about, but says another name sharing a word with it) moves after
   the other hits; score order is kept otherwise. Notes that name nothing, such as a linked decision note, keep their
   place. Raw `search()` ranking is unchanged (pinned by
   `test_search_that_skips_notes_ranks_exactly_like_reading_every_posting`).

Unit tests: `tests/test_verifier_named_subjects.py` (4 of its 5 tests fail on `origin/main`; the fifth guards
against false replacements) and `tests/test_vs_naive_rag_bench.py` (the benchmark itself). Full suite on a Linux VM: 2,688 passed, 4 skipped. ColdMemory-Bench v1 keeps every score; its
ColdMemory arm's tokens moved slightly (140.9 -> 140.3 per question), so `docs/bench-v1.md` was regenerated.

## How each arm works

- **ColdMemory**: the real MCP server over stdio (`memory_ask`, disk backend, 180-word brief), one compiled bundle per
  vault.
- **Naive BM25 top-5**: standard chunk RAG. 1,024-character line windows with a 768-character stride, each prefixed
  with its file path, ranked by Okapi BM25 (k1 1.2, b 0.75) over the same stemmed terms ColdMemory uses, top 5 windows
  returned. Indexed once per vault.
- **Raw full dump**: every file in the vault, read from disk on every question.

## Scoring

- Exact and rules: the target sentence must appear in the output.
- Updated and retracted: pass needs the current sentence present and the old sentence absent unless the arm marks
  it (`[STALE ...]` or named in an "out of date" warning; a "Possible conflict" warning stops it counting as bleed but
  not as a pass). Stale bleed = the old sentence is shown with no such mark.
- Abstain: questions about a service/client that does not exist (shares one word with a real one) or about a
  qualifier never written down (e.g. the "canary" port when only staging and production exist). Pass = the arm says
  no match, or shows none of the near-miss sentences.

## Honest limits

- BM25 is about 15x faster per query (in-process vs a stdio MCP round trip with live disk re-reads), and BM25 ties ColdMemory
  on plain needle and rule recall here. The edge is in changed facts, retractions, abstention and prompt size.
- Abstention is ColdMemory's weakest slice (40/80) and it never said "no match" here: it shows the closest real
  lines, usually without a weak-match flag. It passes when those lines are not the near-miss facts. Not fixed here: BM25 does not beat it, and a lexical "no match" rule would also
  refuse good paraphrased questions.
- 10 retraction questions still bleed: the question wording drifts from the note ("sync offsite every night" vs
  "nightly offsite sync", "net-90 payment terms" vs "net-90 terms"), so the two notes no longer cover the same words
  and are not compared. This is the deliberate trade-off that keeps staging/production facts apart.
- Vaults are generated, so the slices are clean by construction. Real vaults are messier.
