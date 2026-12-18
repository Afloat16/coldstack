"""DolphinBench-style long-horizon memory test for ColdMemory. Local, stdlib only, no model calls, $0.

A fixed seed builds a few hundred dated session notes about vendors and the people who run them. Prices, owners
and deadlines change across sessions; near-duplicate vendor names and chatter add noise. Every task's answer comes
from the generator's own timeline, never from a hand-written key. Each task asks ColdMemory's real MCP
`memory_ask` tool and scores only the evidence it returns:

- recall: the first quote that names the vendor holds the value, for a fact that never changed.
- update: the same, for a fact that changed one or more times; the first quote must hold the newest value.
- stale: asked with the old value in the question; correct when the first quote holds the newest value and no
  quote shows an old value without the new one.
- multihop: which team the current account owner sits on; needs the owner line and that person's team line.

Stale bleed is the share of change tasks where a quote shows a superseded value without the current one. A stale
flag counts only when the answer calls out of date the very note that first stated a superseded value of that fact.
"""

import argparse
import json
import math
import random
import re
import statistics
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

SEED = 7
SESSIONS = 240
START = date(2026, 1, 5)
BRIEF_WORDS = 180

STEMS = ("Orchid Orchard|Harbor Harbour|Kestrel Kessel|Lumen Lumina|Marlin Marlow|Cobalt Cobble|Quarry Query|"
         "Vesper Vesta|Juniper Jupiter|Saffron Salmon|Tundra Tandem|Willow Willoughby|Basalt Balsam|"
         "Cinder Cedar|Garnet Gannet|Onyx Onyxa|Pylon Python|Zephyr Zephyra|Alder Alden|Yarrow Yardley|Falcon Falconer|"
         "Heron Herald|Indigo Indio|Lantern Lanterna|Maple Mapleton|Nimbus Nimble|Opal Opaline|Prairie Prairo|"
         "Raven Ravel|Sable Sabre").split("|")
KINDS = "Freight|Logistics|Analytics|Payroll|Hosting|Security".split("|")
FIRST = ("Mirela Ravi Ines Tomasz Aiko Bruno Chidi Dana Esme Farid Greta Hugo Ilse Jonah Kofi Leila Mateo Nadia "
         "Oskar Priya Quinn Rosa Sami Talia Uma Viktor Wanjiru Xavi Yusuf Zora").split()
LAST = "Okafor Lindqvist Moreau Petrov Tanaka Silva Adeyemi Novak Haddad Kowalski Byrne Castillo Duarte".split()
TEAMS = "Platform|Payments|Growth|Data|Risk|Support|Infra|Mobile".split("|")
MONTHS = "January February March April May June July August September October November December".split()
CHATTER = (
    "We spent ten minutes on the office coffee machine again.",
    "Someone asked whether the quarterly offsite is still in Lisbon.",
    "The dashboard was slow this morning; nobody filed a ticket.",
    "Reminder to update the shared calendar before Friday.",
    "We agreed to keep standups to fifteen minutes.",
    "The wiki search keeps returning last year's onboarding page.",
    "A few people are out next week for the school holidays.",
    "The demo recording is in the usual drive folder.",
)

PRICE_SAY = ("The {v} contract price is {x} dollars per month.",
             "We pay {v} {x} dollars per month under the current contract.")
PRICE_CHANGE = ("Update: the {v} contract price changed to {x} dollars per month.",
                "{v} renegotiated; the contract price is now {x} dollars per month.",
                "The {v} contract price is {x} dollars per month.")
OWNER_SAY = ("{p} owns the {v} account.", "The {v} account is run by {p}.")
OWNER_CHANGE = ("{p} now owns the {v} account, taking over from {old}.",
                "The {v} account moved to {p}.",
                "{p} owns the {v} account.")
DEADLINE_SAY = ("The {v} migration deadline is {x}.", "{v} must finish its migration by {x}.")
DEADLINE_CHANGE = ("The {v} migration deadline slipped to {x}.",
                   "New date: the {v} migration deadline is now {x}.",
                   "The {v} migration deadline is {x}.")
TEAM_SAY = ("{p} is on the {t} team.", "{p} works in the {t} team.")
TEAM_CHANGE = ("{p} moved to the {t} team.", "{p} is on the {t} team.")
TOPIC = {"price": "dollars", "owner": "account", "deadline": "migration", "team": "team"}

ASK = {
    "price": ("What is the {v} contract price?", "How much do we pay {v} per month?"),
    "owner": ("Who owns the {v} account?", "Who runs the {v} account now?"),
    "deadline": ("When is the {v} migration deadline?", "By what date must {v} finish its migration?"),
}
STALE_ASK = {
    "price": "Is the {v} contract still {x} dollars per month?",
    "owner": "Does {x} still own the {v} account?",
    "deadline": "Is the {v} migration deadline still {x}?",
}
HOP_ASK = ("Which team is the person who owns the {v} account on?",
           "What team does the current {v} account owner work in?")


def _when(day):
    return f"{MONTHS[day.month - 1]} {day.day}"


class World:
    """The vendors, people and their dated fact timelines."""

    def __init__(self, seed=SEED):
        rng = random.Random(seed)
        self.rng = rng
        people = sorted({f"{f} {l}" for f in FIRST for l in LAST})
        rng.shuffle(people)
        self.people = people[:48]
        self.vendors = []
        for pair in STEMS:
            kind = rng.choice(KINDS)
            self.vendors += [f"{stem} {kind}" for stem in pair.split()]
        self.sibling = {}
        for i in range(0, len(self.vendors), 2):
            a, b = self.vendors[i], self.vendors[i + 1]
            self.sibling[a], self.sibling[b] = b, a
        self.end = START + timedelta(days=SESSIONS - 1)
        self.facts = {}
        for v in self.vendors:
            self.facts[(v, "price")] = self._timeline(lambda: rng.randrange(18, 120) * 50)
            self.facts[(v, "owner")] = self._timeline(lambda: rng.choice(self.people))
            self.facts[(v, "deadline")] = self._timeline(
                lambda: _when(self.end + timedelta(days=rng.randrange(10, 200))))
        for p in self.people:
            self.facts[(p, "team")] = self._timeline(lambda: rng.choice(TEAMS), changes=(0, 0, 0, 1))

    def _timeline(self, pick, changes=(0, 0, 1, 1, 2, 3)):
        rng = self.rng
        first = rng.randrange(SESSIONS // 3)
        days = [first, *sorted(rng.sample(range(first + 1, SESSIONS), rng.choice(changes)))]
        values = []
        for _ in days:
            value = pick()
            while values and value == values[-1]:
                value = pick()
            values.append(value)
        return [(START + timedelta(days=d), value) for d, value in zip(days, values)]

    def current(self, key, attr):
        return self.facts[(key, attr)][-1][1]


def _line(world, key, attr, index):
    rng = world.rng
    timeline = world.facts[(key, attr)]
    value = timeline[index][1]
    if attr == "team":
        return rng.choice(TEAM_CHANGE if index else TEAM_SAY).format(p=key, t=value)
    if attr == "owner":
        if index:
            return rng.choice(OWNER_CHANGE).format(p=value, v=key, old=timeline[index - 1][1])
        return rng.choice(OWNER_SAY).format(p=value, v=key)
    say, change = {"price": (PRICE_SAY, PRICE_CHANGE), "deadline": (DEADLINE_SAY, DEADLINE_CHANGE)}[attr]
    return rng.choice(change if index else say).format(v=key, x=value)


def generate(root, seed=SEED):
    """Write one dated note per session day and return the world that made them."""
    world = World(seed)
    rng = world.rng
    by_day = {}
    for (key, attr), timeline in world.facts.items():
        for index, (day, _) in enumerate(timeline):
            by_day.setdefault(day, []).append(_line(world, key, attr, index))
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for n in range(SESSIONS):
        day = START + timedelta(days=n)
        lines = by_day.get(day, [])
        lines += rng.sample(CHATTER, rng.randrange(1, 4))
        rng.shuffle(lines)
        topic = rng.choice(("weekly sync", "vendor review", "planning", "account check-in", "retro"))
        body = "\n".join(f"- {line}" for line in lines)
        (root / f"{day.isoformat()}-session-{n + 1:03d}.md").write_text(
            f"# Session {n + 1}: {topic}\n\nDate: {day.isoformat()}\n\n{body}\n")
    return world


def tasks(world):
    """Every task with its expected answer, all derived from the world timelines."""
    rng = random.Random(world.rng.random())
    out = []
    for (key, attr), timeline in sorted(world.facts.items()):
        if attr == "team":
            continue
        value = timeline[-1][1]
        old = [v for _, v in timeline[:-1]]
        ask = rng.choice(ASK[attr]).format(v=key)
        family = "update" if old else "recall"
        days = [day.isoformat() for day, _ in timeline[:-1]]
        out.append(dict(family=family, attr=attr, entity=key, query=ask, expect=value, stale=old, stale_days=days))
        if old:
            out.append(dict(family="stale", attr=attr, entity=key, expect=value, stale=old, stale_days=days,
                            query=STALE_ASK[attr].format(v=key, x=old[-1])))
        if attr == "owner":
            team = world.facts[(value, "team")]
            out.append(dict(family="multihop", attr="team", entity=key, owner=value, expect=team[-1][1],
                            stale=[v for _, v in team[:-1]], stale_days=[d.isoformat() for d, _ in team[:-1]],
                            query=rng.choice(HOP_ASK).format(v=key)))
    for i, task in enumerate(out):
        task["id"] = f"t{i:03d}"
        task["sibling"] = world.sibling.get(task["entity"])
    return out


_CITE = re.compile(r'^- (.+?):(\d+)(?:-(\d+))? \[([^\]]+)\]\n  "(.*)"$', re.M)
_STALE_SECTION = re.compile(r"^Stale notes\n((?:- .*\n?)*)", re.M)


def _has(text, phrase):
    return re.search(rf"(?<![\w-]){re.escape(phrase)}(?![\w-])", text) is not None


def parse(text):
    """Cited quotes in rank order and the stale-note lines of one memory_ask answer."""
    sources = text.split("\nSynthesized Context", 1)[0]
    quotes = [m[5] for m in _CITE.finditer(sources)]
    stale = _STALE_SECTION.search(sources)
    return quotes, (stale[1] if stale else "")


def grade(task, text):
    quotes, stale_lines = parse(text)
    entity, expect, sibling = task["entity"], str(task["expect"]), task["sibling"]
    if task["family"] == "multihop":
        owner = task["owner"]
        own = any(_has(q, entity) and _has(q, owner) for q in quotes)
        first = next((q for q in quotes if _has(q, owner) and _has(q, "team") and not _has(q, entity)), "")
        correct = own and _has(first, expect)
    else:
        first = next((q for q in quotes if _has(q, entity) and _has(q, TOPIC[task["attr"]])), "")
        correct = _has(first, expect)
    named = [q for q in quotes if _has(q, task.get("owner", entity))]
    bleed = any(_has(q, str(old)) and not _has(q, expect) for q in named for old in task["stale"])
    ahead = quotes[:quotes.index(first)] if first in quotes else quotes
    confused = bool(sibling) and any(_has(q, sibling) for q in ahead)
    warned = re.findall(r"(\d{4}-\d{2}-\d{2})-session-\d{3}\.md (?:may be|is) out of date", stale_lines)
    flagged = bool(set(warned) & set(task["stale_days"]))
    if task["family"] == "stale":
        correct = correct and not bleed
    return dict(correct=correct, bleed=bleed, confused=confused, flagged=flagged)


def _pct(values, q):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))]


def run(seed=SEED, limit=None):
    from coldmemory.benchmark import Client, tokens
    from coldmemory.cartridge_spec import compile_bundle
    from coldmemory.ingest import parse_source

    with tempfile.TemporaryDirectory() as work:
        base = Path(work).resolve()
        notes = base / "notes"
        world = generate(notes, seed)
        todo = tasks(world)[:limit]
        started = time.perf_counter()
        compile_bundle(base / "store", "dolphin", [parse_source(f"obsidian:{notes}")])
        compile_ms = (time.perf_counter() - started) * 1000
        rows = []
        with Client(base / "store", "--backend", "disk") as client:
            client.call("memory_ask", query="warm up", max_words=BRIEF_WORDS)
            for task in todo:
                started = time.perf_counter()
                text = client.call("memory_ask", query=task["query"], max_words=BRIEF_WORDS)
                ms = (time.perf_counter() - started) * 1000
                rows.append(task | grade(task, text) | dict(ms=ms, tokens=tokens(text)))
        return summarize(rows, world, compile_ms, seed)


def summarize(rows, world, compile_ms, seed=SEED):
    def share(items, field):
        return round(100 * sum(r[field] for r in items) / len(items), 1) if items else None

    families = {}
    for name in ("recall", "update", "stale", "multihop"):
        items = [r for r in rows if r["family"] == name]
        families[name] = dict(tasks=len(items), accuracy=share(items, "correct"))
    changed = [r for r in rows if r["stale"]]
    near = [r for r in rows if r["sibling"]]
    ms = [r["ms"] for r in rows]
    toks = [r["tokens"] for r in rows]
    return dict(
        seed=seed, sessions=SESSIONS, vendors=len(world.vendors), people=len(world.people), tasks=len(rows),
        overall_accuracy=share(rows, "correct"), families=families,
        stale_bleed_rate=share(changed, "bleed"), stale_flag_rate=share(changed, "flagged"),
        near_duplicate_confusion_rate=share(near, "confused"),
        latency_ms=dict(p50=round(_pct(ms, 0.5), 1), p95=round(_pct(ms, 0.95), 1), compile=round(compile_ms, 1)),
        evidence_tokens=dict(mean=round(statistics.mean(toks), 1), total=sum(toks)),
        api_cost_usd=0.0,
        misses=[{k: r[k] for k in ("id", "family", "query", "expect", "bleed", "confused")}
                for r in rows if not r["correct"]],
    )


def report(result):
    f = result["families"]
    lines = [
        "# DolphinBench-style ColdMemory run",
        "",
        f"{result['tasks']} tasks over {result['sessions']} session notes, seed {result['seed']}. "
        "Local only, no model calls.",
        "",
        "| Measure | Value |",
        "|---|---|",
        f"| Overall accuracy | {result['overall_accuracy']}% |",
        *(f"| {name} accuracy ({f[name]['tasks']} tasks) | {f[name]['accuracy']}% |" for name in f),
        f"| Stale bleed (lower is better) | {result['stale_bleed_rate']}% |",
        f"| Older note flagged as stale | {result['stale_flag_rate']}% |",
        f"| Near-duplicate confusion (lower is better) | {result['near_duplicate_confusion_rate']}% |",
        f"| Latency p50 / p95 per query | {result['latency_ms']['p50']} / {result['latency_ms']['p95']} ms |",
        f"| Compile time | {result['latency_ms']['compile']} ms |",
        f"| Evidence tokens per query (mean) | {result['evidence_tokens']['mean']} |",
        f"| API cost | ${result['api_cost_usd']:.2f} |",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--json", type=Path, help="write the full result, misses included, here")
    parser.add_argument("--limit", type=int, help="run only the first N tasks")
    parser.add_argument("--seed", type=int, default=SEED, help=f"corpus seed (default {SEED})")
    args = parser.parse_args(argv)
    result = run(seed=args.seed, limit=args.limit)
    if args.json:
        args.json.write_text(json.dumps(result, indent=2) + "\n")
    print(report(result), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
