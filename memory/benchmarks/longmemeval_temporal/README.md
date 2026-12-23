# LongMemEval-style temporal, aggregation and abstention benchmark

A seeded, offline test of three question types that memory tools often get wrong. It needs no model, no API
key and no network.

```sh
python3 benchmarks/longmemeval_temporal/run.py --seed 7            # scores as JSON
python3 benchmarks/longmemeval_temporal/run.py --show-failures     # plus every missed question and its answer
```

`run.py` writes a vault of dated session notes (`YYYY-MM-DD.md`, one per day, about 320 notes) and asks the
real ColdMemory disk engine 300 scored questions plus 100 controls. Every fact, name, date and amount comes
from the seed. No answer is written into the code.

| Category | Questions | Correct when the answer shows |
|---|---|---|
| Temporal | 100: what was used before a switch; days between two events; which event came later | the old value, or both event dates |
| Aggregation | 100: clients one team onboarded in a named month; total of several GPU run costs | every client, or every cost |
| Abstention | 100: a named person or client asked about something the vault records only for others | the clean "No verified match" refusal |
| Control | 100: the near-miss facts that do exist, asked directly | the value |

Abstention also reports the **false-answer rate** (any answer that is not a refusal) and the **confident false
rate** (a false answer without the "Weak match" warning). Aggregation reports how often the other month's
onboarding leaked in. Controls stop a gate that refuses everything from scoring well.

Grading checks what ColdMemory shows the model: the evidence strings must appear in the answer. The model
still has to do the arithmetic.

## Results, 2026-12-16

Untouched `main` against this change, three seeds, same generator. Accuracy is the share of questions graded
correct; seed 7 / 11 / 23.

| Measure | main | this change |
|---|---|---|
| Temporal | 90% / 89% / 90% | 92% / 93% / 94% |
| Aggregation | 52% / 53% / 52% | 75% / 81% / 80% |
| - clients onboarded in a month | 6% / 6% / 6% | 52% / 62% / 62% |
| - total of GPU run costs | 98% / 100% / 98% | 98% / 100% / 98% |
| Abstention (clean refusal) | 0% / 0% / 0% | 89% / 95% / 86% |
| False-answer rate | 100% / 100% / 100% | 11% / 5% / 14% |
| Confident false-answer rate | 66% / 70% / 77% | 1% / 2% / 8% |
| Controls (near-miss facts that exist) | 100% / 100% / 100% | 100% / 100% / 100% |
| Overall (300 scored) | 47.3% / 47.3% / 47.3% | 85.3% / 89.7% / 86.7% |
| Median answer time | 12.0 / 11.1 / 10.7 ms | 12.5 / 12.1 / 12.8 ms |

Known gap: when two clients sit in the same session note, the answer quotes only the best line of that note,
so one of them can be missing.
