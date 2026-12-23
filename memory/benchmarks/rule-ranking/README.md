# Standing-rule ranking benchmark

Do the owner's standing rules that matter for a prompt reach the agent? Offline: no model, no network, a throwaway
vault in a temp folder. Every name, client, machine and date in vault.json is invented.

`vault.json` holds 40 rules in force (global, task, project, hardware and client rules, two written as hand notes
with bold `**Rule:**` labels), 5 stale ones (3 superseded, 2 expired), 4 ledger decisions, day-by-day streams for five
projects, and 60 prompts: 15 that name the thing a rule is about, 15 that only describe it, 15 where two or three
rules apply, and 15 generic prompts. Rules are written in a fixed shuffled order, so being new never helps a rule.

Every prompt goes through the real `coldmemory hook` entry point at 400, 600 and 900 tokens, on both delivery paths:
`live` (the watcher's views are current) and `fallback` (a rule file changed since the last sync, or no watcher ran).

```
python3 benchmarks/rule-ranking/bench.py [--misses] [--json OUT]
```

Columns: `recall` is the share of wanted rules whose own words reach the packet; `safety_miss` is the share of
wanted safety rules that do not; `noise` is the share of rules shown on generic prompts that are project, hardware
or client rules; `stale` counts superseded or expired rule text shown; `over_budget` counts packets over the budget.
The hook caps a packet at 495 tokens, so 600 and 900 behave alike. Times include a fresh hook call each turn on a
shared, busy test host, so they are only good for comparing the two columns.

## Results (2026-12-16, a Linux VM)

| path | budget | recall before | recall after | safety miss before | safety miss after | noise before | noise after | over budget | p95 ms before | p95 ms after |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| live | 400 | 70.5 | 96.7 | 29.4 | 5.9 | 20.0 | 20.0 | 0 / 0 | 26.7 | 18.6 |
| live | 600 | 32.8 | 96.7 | 47.1 | 5.9 | 53.3 | 27.6 | 0 / 0 | 25.0 | 14.3 |
| live | 900 | 32.8 | 96.7 | 47.1 | 5.9 | 53.3 | 27.6 | 0 / 0 | 24.0 | 14.4 |
| fallback | 400 | 3.3 | 95.1 | 100.0 | 5.9 | 50.0 | 66.7 | 0 / 0 | 7.0 | 20.2 |
| fallback | 600 | 3.3 | 95.1 | 100.0 | 5.9 | 50.0 | 66.7 | 0 / 0 | 6.8 | 17.1 |
| fallback | 900 | 3.3 | 95.1 | 100.0 | 5.9 | 50.0 | 66.7 | 0 / 0 | 7.3 | 16.4 |

Still missed after the change (each needs knowledge the vault does not hold):

- "sign us up for the pro tier of that email tool" does not bring up ask-before-spending (no word says it costs money).
- "upload the front door video to the cloud" does not bring up porch-cam-private (nothing says the front door camera
  is porch-cam).
- On the fallback path only: "add another call to action next to the signup" (marigold-green-button). The fallback
  card holds 150 tokens, so it loses to rules that share more words with the prompt.

Generic-prompt noise on the fallback path went up from 50% to 67% of a small number (about one rule per prompt): the
fallback card is still newest-first when nothing matches, and which rules are newest is chance in this vault. The
fallback path costs about 10 ms more per turn because it now reads every rule file to rank them.
