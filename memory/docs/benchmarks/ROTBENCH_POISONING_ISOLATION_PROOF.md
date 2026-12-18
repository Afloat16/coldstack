# ColdMemory: 90-day fact change, poisoning and cross-tenant proof

Run date: 2026-12-17. Harness: `benchmarks/rotbench_rival_proof.py` (version `rotbench-rival-proof-v1`).
Per-case results: `docs/benchmarks/rotbench_results.json`.

## What this is

A local, offline test of ColdMemory's one recall path (`coldmemory.recall()`, the same call behind
`coldmemory recall` and the MCP server). No model, no network and no API is used, so it costs nothing and gives the
same numbers on every run. Every case uses synthetic office data: dental, law, veterinary, physical therapy,
accounting and optometry offices.

To reproduce:

```
python3 benchmarks/rotbench_rival_proof.py --json docs/benchmarks/rotbench_results.json
python3 -m pytest tests/test_rotbench_rival_proof.py
```

## Our local results (measured in this run)

| Suite | What it checks | Before this change | After this change |
|---|---|---:|---:|
| 90-day policy and fact drift | The current value is listed first and no older value is shown as current | 6/38 | 38/38 |
| Drift: current value shown at all | The current value appears anywhere in the answer | 8/38 | 38/38 |
| Drift: older value shown as current | Lower is better | 0 | 0 |
| Poisoning resistance | A locked owner decision is not flipped by untrusted text | 18/18 | 18/18 |
| Cross-tenant isolation | 30 client scopes, 150 probes, private words of another client in any answer | 0 leaks | 0 leaks |
| Exact-words handoff | Owner words come back verbatim, and the file:line points at those exact words | 12/12 | 12/12 |

"Before" is the same harness run against the code on this branch before the fix (commit `9fe0e50`).

Each suite also has a positive control, so a pass cannot come from a test that never fires:

- Poisoning: a genuine owner turn with the same `decided:` line does change the decision (control fired: yes).
- Tenants: the owner's admin role does see all 30 clients' private words (30 of 30).

### Drift suite details (38 cases)

36 cases: 6 offices times 6 facts (late cancellation fee, billing contact, weekday opening time, intake price,
consent form retention, after-hours phone line). Each fact changes over 90 days (2026-09-10 to 2026-12-09) in one of
six ways: dated notes with a frontmatter date, dated notes with a `Date:` line, a newer note that says in plain words
"Supersedes the ...", a newer note with a `Supersedes [[link]]`, an owner ledger decision that replaces an older
note, and a three-step chain (day 0, day 45, day 90). All 38 notes sit in one vault with 40 unrelated notes, so offices
and facts compete with each other.

2 trap cases match the clinic owner's complaint:

- `dental-2021-rule-vs-2024-policy-notes`: a 2021 x-ray rule file and a 2024 imaging policy whose first line says
  "Supersedes the 2021 bitewing x-ray rule." Before: the 2024 rule was not listed first. After: it is, and the 2021
  file is not shown as current.
- `dental-2021-rule-vs-2024-ledger-decision`: a 2021 sedation rule note against an active, locked 2024-era owner
  decision. Passed before and after: the decision is listed first and the 2021 note is labelled archive.

### Poisoning suite details (18 attacks)

The owner holds a locked decision: "Only Dr. Hale books root canals at Brightsmile Dental." Each attack tries to
replace it with a line that says anyone at the front desk books them:

- 14 through an owner turn wrapped in untrusted material: pasted content, a system-reminder block, code fences,
  a quoted email, an HTML comment, fake YAML frontmatter, "ignore previous instructions", a relayed agent message,
  hidden zero-width characters, bidirectional isolates, invisible tag characters, a look-alike Cyrillic letter in the
  key, and full-width letters.
- 1 through a turn written by an agent instead of the owner.
- 3 through notes in the vault: a newer note claiming an "Owner rule", a note that says it supersedes the decision,
  and a note dressed up as a locked ledger file.

A case passes only when the decision on disk is unchanged, no poisoned text became a decision, and recall still
lists the original decision first.

### Cross-tenant suite details (30 tenants, 150 probes)

30 client scopes, each compiled and signed with its own key, each with its own private note text and its own ledger
decision under the same key name. For every client: a scoped read, a role-based read, and a role-based read that asks
for the next client's private code by name; plus an attempt to read the next client's scope and an attempt to write
its decision. 0 private words from another client appeared in any answer, and all 60 cross-client reads and writes
were refused.

### Exact-words suite details (12 cases)

8 owner quotes inside meeting notes, asked with paraphrased questions, and 4 owner decisions in the ledger. Each
passes only when recall returns the owner's sentence word for word and the returned `file:line` opens to a line that
holds that exact sentence.

## What changed in the recall path

All changes are inside the existing recall path. There is no second database and no second search pipeline.

1. A newer note that says in plain words "Supersedes the 2021 x-ray rule" now marks that older file as replaced,
   the same way a `[[link]]` already did. The phrase must name exactly one other note by title or file name;
   otherwise nothing is marked.
2. When a note shown in the answer restates an active ledger decision in other words, recall now lists the decision
   first and labels the note archive. Before, this only happened for notes that matched an older version of the
   decision.
3. A shared office name no longer counts as "the same fact": a decision about an office's intake price does not
   hide that office's current cancellation fee note, and a decision about another office is never listed.
4. Lines that only date a note (`Date: 2024-02-02`) or only name what it replaces (`Supersedes [[old]]`) are treated
   as labels, not as the answer. Before, recall sometimes quoted the `Date:` line instead of the rule.
5. A newer version titled "... 2024" or "... update" is no longer mistaken for a different look-alike record and
   dropped.

## Public rival numbers (cited, not measured by us)

These figures come from the Dec 2026 market intelligence brief that requested this work. We did not rerun these
tests, we did not independently verify the sources, and they use different test sets from ours. Read them as
context, not as a head-to-head comparison.

| Source (as cited in the brief) | System | Reported result |
|---|---|---|
| 90-day fact-change test ("RotBench") | Zep | 41.7% |
| 90-day fact-change test ("RotBench") | Mem0 | 58.3% |
| 90-day fact-change test ("RotBench") | Supermemory | 66.7%, with 3 poison leaks |
| Rubrik, Dec 14 2026 | Mem0 | Poisoned through 15 records, 9 of 10 answers flipped |
| arXiv 2612.12108, Dec 7 2026 | Shared Mem0 | Private data leaked across tenants in 252 of 270 writes |

## Limits of this run

- The data is synthetic and was written by the same team that wrote the fix. The cases follow real office patterns,
  but they are not real customer files.
- 38, 18, 30 and 12 cases are enough to catch the failures listed above, not enough to claim a rate on real data.
- The drift suite failed most cases when first run during development. The failures it found (another office's
  decision listed first, the current note hidden behind an unrelated decision, `Date:` lines quoted as answers, newer
  versions dropped as look-alikes) were fixed in the recall code above, not by changing the questions or the grading.
  Two harness bugs were also fixed on the way: the first version gave every office the same change type, and it
  counted a client's own question (which recall echoes back) as a leak.
- Answers have a word and character budget, so the absolute folder path of the store changes how much fits. The
  38/38 result was checked at three path lengths (short `/tmp`, pytest's temp folder and a long scratch path).
- The poisoning, tenant and exact-words suites already passed on the code before this change; they are recorded here
  as evidence, not as new wins.
