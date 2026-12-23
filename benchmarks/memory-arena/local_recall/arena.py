"""Offline retrieval only. Execute inside the isolated workspace described in README."""
import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import threading

CASES = [
    ("Orchard dispatch collects glazed tiles every Tuesday.", "orchard dispatch", "tiles pickup"),
    ("Orchard finance approves shipping refunds on Thursday.", "orchard refunds", "shipping reimbursements"),
    ("Meridian dispatch sends copper samples by rail.", "meridian dispatch", "samples transport"),
    ("Meridian finance invoices customers in euros.", "meridian invoices", "currency customers"),
    ("Glasshouse repairs need an amber permit from facilities.", "glasshouse repairs", "facilities permission"),
    ("Glasshouse volunteers plant basil on Saturday.", "glasshouse volunteers", "basil schedule"),
    ("Cedar library returns are accepted at the west gate.", "cedar returns", "library dropoff"),
    ("Cedar bakery stocks rye loaves after noon.", "cedar bakery", "bread availability"),
    ("Harbor library opens the archives by appointment.", "harbor archives", "library booking"),
    ("Harbor bakery accepts advance orders for wedding cakes.", "harbor orders", "cake reservations"),
    ("Lantern staging deploys require approval from the shift lead.", "lantern staging", "deployment authorization"),
    ("Lantern production backups expire after eight weeks.", "lantern backups", "production retention"),
]
DOCS = {hashlib.sha256(row[0].encode()).hexdigest()[:8]: "# Record\n\n" + row[0] + "\n" for row in CASES}
QUERIES = [(row[i], key) for i in (1, 2) for key, row in zip(DOCS, CASES, strict=True)]


def coldmemory():
    from coldmemory import cartridge_spec
    from coldmemory.ingest import Source
    from coldmemory.verifier import Engine

    with tempfile.TemporaryDirectory() as name:
        root = Path(name) / "notes"
        root.mkdir()
        for key, body in DOCS.items():
            (root / (key + ".md")).write_text(body)
        bundle = cartridge_spec.compile_bundle(Path(name) / "store", "demo", [Source("obsidian", "notes", str(root))])
        engine = Engine(bundle)
        engine.refresh()
        return [[Path(h.key).stem for h in engine.search(q, 3)[0]] for q, _ in QUERIES]


async def neptune():
    import httpx
    import tantivy
    from starlette.applications import Starlette
    from neptune_memory.episode_index.daemon import _build_routes, build_schema

    schema = build_schema()
    index = tantivy.Index(schema)
    routes = _build_routes(schema, index, index.writer(), threading.Lock())
    app = Starlette(routes=routes)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://in-process") as client:
        for key, body in DOCS.items():
            doc = dict(episode_id="episode/E-" + key, created="2026-01-01T00:00:00Z", description=body)
            (await client.post("/index", json=doc)).raise_for_status()
        results = []
        for q, _ in QUERIES:
            response = await client.get("/search", params=dict(q=q, limit=3))
            results.append([h["episode_id"].removeprefix("episode/E-") for h in response.raise_for_status().json()])
        return results


def gbrain():
    cli = Path("/brain/src/cli.ts")

    def run(*args, body=None):
        return subprocess.run(["bun", str(cli), *args], input=body, text=True,
                              stdout=subprocess.PIPE, check=True, timeout=120).stdout

    run("init", "--pglite", "--no-embedding")
    for key, body in DOCS.items():
        run("put", key, body=body)
    return [[h["slug"] for h in json.loads(run("search", q, "--limit", "3", "--json"))] for q, _ in QUERIES]


def score(results, queries):
    ranks = []
    for hits, (_, expected) in zip(results, queries, strict=True):
        if len(hits) > 3 or set(hits) - DOCS.keys() or len(set(hits)) != len(hits):
            raise ValueError(hits)
        ranks.append(hits.index(expected) + 1 if expected in hits else 0)
    return ranks.count(1), sum(bool(r) for r in ranks), round(sum(1 / r for r in ranks if r) / len(ranks), 3)


if __name__ == "__main__":
    for name, run in [("ColdMemory", coldmemory), ("Neptune episode index", lambda: asyncio.run(neptune())),
                      ("GBrain", gbrain)]:
        hits = run()
        print(name, score(hits, QUERIES), flush=True)
        print(json.dumps(hits), flush=True)
