# Local retrieval on 12 short notes

This optional lane measures document ranking. Its scores are separate from the
180-day Memory Arena. The corpus contains 12 hand-written synthetic notes,
six pairs with overlapping names. Each engine receives identical Markdown,
insertion order, opaque eight-digit hexadecimal IDs and 24 two-word queries.
The first 12 use literal terms. The other 12 include alternate descriptions.
Each query has one relevant note. These examples are public development
fixtures and are too small to establish general product superiority.

## Results on a Linux VM

| Local retrieval path | First hit correct / 24 | Correct in top three / 24 | MRR@3 |
| --- | ---: | ---: | ---: |
| ColdMemory Engine.search | 21 | 22 | 0.896 |
| GBrain PGlite keyword search | 22 | 23 | 0.938 |
| NeptuneMemory Tantivy episode index | 20 | 21 | 0.854 |

Two fresh runs gave the same scores. The two irrelevant results for
`orchard dispatch` swapped second and third position in the episode index.
All other returned ID sequences matched.

Each adapter asks for three results and preserves the returned order. A miss
earns zero. MRR@3 averages reciprocal rank across all 24 queries, including
misses. Missing responses, duplicate hits, unknown IDs and excess rows abort
scoring. The program prints each score and the raw IDs in query order.
No reranking, answer generation, embeddings, hosted graph, API calls or judge
are involved. The run cost $0 in API charges.

ColdMemory uses a compiled local bundle. GBrain uses its CLI with embeddings
disabled. NeptuneMemory uses the upstream episode daemon's index and search
handlers through an in-process ASGI transport. This covers only its lexical
component. The managed Neptune graph and end-to-end memory experience remain
unmeasured. No conclusions about writes, forgetting, privacy or latency
follow from this lane.

## Reproduction

Use an isolated Linux x86-64 workspace. Prepare public dependencies separately
before testing. The runner never downloads anything. Pass a directory with
these four entries.

1. `brain/` contains [GBrain at 35247fd](https://github.com/garrytan/gbrain/tree/35247fd397366231bad5c2b986c9c1134a78a495)
   (MIT), with `bun install --ignore-scripts --frozen-lockfile` run in that checkout.
2. `neptune/` contains [NeptuneMemory at bcf9ead](https://github.com/aws/neptune-memory/tree/bcf9ead3b178254723acdb7177e359a0bc7009ba)
   (Apache-2.0).
3. `bun` is the Bun 1.4.4 baseline executable.
4. `venv/` is a Python 3.12.15 environment with tantivy 0.27.0, starlette
   1.10.0 and httpx 0.29.0. The interpreter symlink must point directly
   to the installed interpreter.

From the ColdMemory repository root, with Bubblewrap and user namespaces
available, run

```sh
python3 -B -m unittest discover -s tests -p test_local_recall_score.py
bash benchmarks/memory-arena/local_recall/run.sh "$DEPS"
```

The script checks the rival commits, creates a fresh temporary home, clears
the environment, mounts source trees read-only and isolates the network.
Use clean dependency directories without personal data or credentials.
