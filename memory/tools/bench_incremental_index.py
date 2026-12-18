"""Time `coldmemory sync` and the next question after small edits to a large synthetic vault.

    python tools/bench_incremental_index.py --notes 5000 --rounds 3 [--code CHECKOUT] [--profile]

--code runs another checkout's package, so one script times the code before and after a change on the same bytes."""

import argparse
import json
import os
import random
import shutil
import sys
import tempfile
import time
from argparse import Namespace
from pathlib import Path

WORDS = ("team service customer weekly review change update owner window limit retry report budget number screen error "
         "alert request storage record export import schedule meeting project branch feature design partner contract "
         "account session message version region metric latency failure recovery checklist reason result option plan "
         "decision before after because during should must never always first second third next").split()
SYLLABLES = "ba ce di fo gu ha je ki lo mu na pe qui ro su ta ve wi xo yu za bri cla dro fle gra".split()


def name(rng, parts=3):
    return "".join(rng.choice(SYLLABLES) for _ in range(parts))


def write_note(vault, number, version=0):
    """Note `number`; each version keeps the title and changes the prose and the number of sections."""
    rng, fixed = random.Random(f"{number}-{version}"), random.Random(number)
    title = f"{WORDS[number % len(WORDS)].title()} {name(fixed)} {number}"

    def prose(words):
        return " ".join(rng.choice(WORDS) if rng.random() < 0.8 else name(rng) for _ in range(words)).capitalize() + "."

    lines = ["---", f"title: {title}", f"tags: [{WORDS[number % 20]}]", f"date: 2026-{number % 12 + 1:02d}-11", "---", "",
             f"# {title}", "", prose(rng.randint(40, 120))]
    for part in range(rng.randint(1, 5)):
        lines += ["", f"## {WORDS[rng.randrange(len(WORDS))].title()} {part}", ""]
        lines += [f"- {prose(rng.randint(8, 24))}" for _ in range(rng.randint(2, 8))]
    if number:
        lines += ["", f"See [[note-{fixed.randrange(number):05d}]]."]
    path = vault / f"{number % 40:02d}" / f"note-{number:05d}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--notes", type=int, default=5000)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--code", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--profile", action="store_true", help="print where the first one-note sync spends its time")
    args = parser.parse_args()
    sys.path.insert(0, str(args.code.resolve()))
    os.environ["COLDMEMORY_NO_USAGE_LOG"] = "1"
    for variable in ("COLDMEMORY_NOTE_CACHE", "COLDMEMORY_INDEX_CACHE", "COLDMEMORY_WALK_SECONDS"):
        os.environ.pop(variable, None)
    from coldmemory import cartridge_spec as spec, sync_cmd
    from coldmemory.ingest import parse_source
    from coldmemory.verifier import Engine

    folder = Path(tempfile.mkdtemp(prefix="coldmemory-incremental-"))
    try:
        vault, store, rng, versions = folder / "vault", folder / "store", random.Random(5), {}
        for number in range(args.notes):
            write_note(vault, number)
        started = time.perf_counter()
        bundle = spec.compile_bundle(store, "notes", [parse_source(f"obsidian:{vault}")])
        spec.warm_index(bundle)
        times = {"first_build_s": round(time.perf_counter() - started, 2)}

        def edit(count):
            for number in rng.sample(range(args.notes), count):
                versions[number] = versions.get(number, 0) + 1
                write_note(vault, number, versions[number])

        def delete(count):
            for number in rng.sample([n for n in range(args.notes) if (vault / f"{n % 40:02d}" / f"note-{n:05d}.md").exists()],
                                     count):
                (vault / f"{number % 40:02d}" / f"note-{number:05d}.md").unlink()

        def sync():
            begin = time.perf_counter()
            payload, _ = sync_cmd.sync_store(Namespace(store=str(store), id="notes"), home=folder, env={})
            assert payload["bundles"][0]["status"] == "updated", payload["bundles"]
            return time.perf_counter() - begin

        if args.profile:
            import cProfile
            import pstats

            edit(1)
            profile = cProfile.Profile()
            profile.runcall(sync)
            pstats.Stats(profile, stream=sys.stderr).sort_stats("cumulative").print_stats(45)
        for label, change, count in (("sync_edit_1", edit, 1), ("sync_edit_10", edit, 10), ("sync_delete_5", delete, 5)):
            for _ in range(args.rounds):
                change(count)
                times.setdefault(label, []).append(round(sync(), 3))
        engine = Engine(spec.load(store, "notes"))
        engine.ask("What is the weekly review plan?")
        for _ in range(args.rounds):
            edit(1)
            begin = time.perf_counter()
            engine.ask("What is the weekly review plan?")
            times.setdefault("ask_after_edit_1", []).append(round(time.perf_counter() - begin, 3))
        engine.close()
        times["index_mib"] = round(sum(p.stat().st_size for p in (store / ".coldmemory-index").iterdir()) / 2**20, 1)
        print(json.dumps({"notes": args.notes, "load": os.getloadavg()[0], **times}))
    finally:
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    main()
