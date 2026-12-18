# Fresh-world benchmark

Each seed builds new synthetic companies: 16 records with code names and look-alike names, six people, dated updates,
conflicting notes, 30 unrelated meeting notes, and owner corrections buried under later messages. Fields, values,
formats (frontmatter, field lines, bullets or one table) and question wording differ per domain. Every question goes
through `memory_ask` with the default 180 words. No model is called, so this measures the evidence an agent receives
and not the final answer a model writes. It is written in the spirit of `gbrain-evals` and is not that benchmark.

```sh
python3 benchmarks/fresh_world/run.py --split dev --show
python3 benchmarks/fresh_world/run.py --split heldout --seeds 90210 4471 77 1209
COLDMEMORY_UNDER_TEST=/path/to/other/checkout python3 benchmarks/fresh_world/run.py --split blind --seeds 90210 4471 77 1209
```

"Evidence shown" means the right value, or every right name, is in the answer. The second column also requires that no
wrong value or wrong record is shown with it. A list cut to fit passes only with the exact total. An unanswerable
question passes only when the answer opens with a no-match or weak-match line.

## Results (`Shown, nothing wrong beside it`, seeds 90210 4471 77 1209)

| Split | Who wrote it | Before (b3ff549) | After, first run | After, final |
|---|---|---:|---:|---:|
| heldout | the author of the code, before the code | 106/349 | 348/349 | 348/349 |
| blind | a separate agent that did not see the code | 122/467 | 407/467 | 435/467 |

The first blind run stated 148 exact totals and 9 were wrong, 5 of them without a warning. Corrections worded in ways
the code did not recognise were the cause. The fix was written from those totals alone, without reading the blind
questions or failures, and the final run has 0 wrong of 148. The first-run column is the fair estimate for wording
nobody has tested.

## Limits

- The worlds are synthetic, small and tidy. Records state facts as `Field: value` lines or tables, so these scores say
  nothing about facts stated in sentences.
- The blind author knew the world generator and the question types, though not the implementation.
- Half of the blind date ranges and 8 of 64 joins still fall back to search. They do not state a wrong total.
