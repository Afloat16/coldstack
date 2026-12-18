"""Seeded synthetic companies asked through memory_ask. No model calls; see README.md for what a pass means."""
import argparse
import hashlib
import json
import os
import random
import re
import statistics
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

REPO = Path(os.environ.get("COLDMEMORY_UNDER_TEST", Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(REPO))
os.environ["COLDMEMORY_NO_USAGE_LOG"] = "1"

from coldmemory import ledger
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server
from coldmemory.verifier import NO_MATCH, WEAK

PEOPLE = ("Dana Reyes", "Omar Haddad", "Priya Nair", "Lukas Brandt", "Mei Tanaka", "Sofia Rossi", "Tom Okafor",
          "Ines Duarte", "Viktor Lund", "Aisha Karim", "Noah Feld", "Clara Voss")
HEADS = ("Birch", "Cobalt", "Lantern", "Juniper", "Marlow", "Quarry", "Saffron", "Tidal", "Umber", "Vesper", "Willow",
         "Zephyr", "Alder", "Bramble", "Cinder", "Drift", "Ember", "Fathom", "Garnet", "Hollow")
CODES = ("Falcon", "Nimbus", "Obsidian", "Pelican", "Quasar", "Rhubarb", "Sextant", "Tundra", "Vortex", "Walnut",
         "Yonder", "Anvil", "Bluejay", "Cricket", "Domino", "Eclipse", "Fjord", "Gecko", "Hazel", "Icicle")
DOMAINS = {
    "dev": [
        dict(kind="client", folder="Clients", tails=("Labs", "Foods", "Freight"),
             cat=("plan", ("Starter", "Growth", "Enterprise")), place=("region", ("Germany", "Japan", "Brazil", "Canada")),
             person="account_manager", office=("office", ("Berlin", "Osaka", "Toronto")), money="annual_value", day="renewal_date",
             ask=dict(count="How many clients are on the {cat} plan?",
                      both="Which clients are on the {cat} plan and based in {place}?",
                      span="Which clients have a renewal date between {a} and {b}?",
                      money="List all clients with an annual value over {n}.",
                      join="Which clients have an account manager in the {office} office?",
                      person="How many clients does {person} manage?",
                      now="What plan is {name} on?", then="What plan was {name} on as of {day}?",
                      lost="What is the insurance broker of {name}?", ghost="What plan is {name} on?",
                      fix="Correction: {name} is on the {cat} plan, not {old}."),
             prose="{name} moved to the {cat} plan."),
        dict(kind="supplier", folder="Suppliers", tails=("Metals", "Glass", "Paper"),
             cat=("tier", ("Bronze", "Silver", "Gold")), place=("country", ("Norway", "Chile", "Vietnam", "Kenya")),
             person="buyer", office=("site", ("Leeds", "Porto", "Denver")), money="yearly_spend", day="audit_date",
             ask=dict(count="Count the suppliers in the {cat} tier.", both="List suppliers in {place} with {cat} tier.",
                      span="Which suppliers have an audit date between {a} and {b}?",
                      money="How many suppliers have yearly spend above {n}?",
                      join="Which suppliers have a buyer at the {office} site?",
                      person="Which suppliers have {person} as buyer?",
                      now="Which tier is {name} in?", then="Which tier was {name} in on {day}?",
                      lost="Who insures {name} against fire?", ghost="Which tier is {name} in?",
                      fix="Actually {name} is {cat} tier now, the {old} tier in the notes is wrong."),
             prose="{name} is now in the {cat} tier."),
    ],
    "heldout": [
        dict(kind="vessel", folder="Fleet", tails=("Star", "Spirit", "Queen"),
             cat=("class", ("Panamax", "Feeder", "Handysize")), place=("flag", ("Malta", "Panama", "Liberia", "Cyprus")),
             person="master", office=("base", ("Rotterdam", "Busan", "Santos")), money="deadweight", day="survey_due",
             ask=dict(count="What is the total number of {cat} vessels?",
                      both="Which {cat} vessels fly the flag of {place}?",
                      span="Which vessels have a survey due from {a} to {b}?",
                      money="Which vessels have a deadweight of more than {n}?",
                      join="Which vessels have a master whose base is {office}?",
                      person="Which vessels is {person} master of?",
                      now="What class is {name}?", then="What class was {name} on {day}?",
                      lost="What is the hull insurance excess for {name}?", ghost="What class is {name}?",
                      fix="{name} should be recorded as {cat} class instead of {old}."),
             prose="{name} was reclassified, its class is {cat}."),
        dict(kind="grant", folder="Grants", tails=("Fellowship", "Fund", "Prize"),
             cat=("stage", ("Draft", "Submitted", "Awarded")),
             place=("funder", ("Wellcome", "Horizon", "Leverhulme", "Nuffield")),
             person="lead", office=("department", ("Chemistry", "History", "Law")), money="budget", day="deadline",
             ask=dict(count="How many grants are at the {cat} stage?", both="Show me every {cat} grant from {place}.",
                      span="List the grants with a deadline between {a} and {b}.",
                      money="How many grants have a budget of at least {n}?",
                      join="Which grants are led by someone in the {office} department?",
                      person="How many grants have {person} as lead?",
                      now="What stage is {name} at?", then="What stage was {name} at on {day}?",
                      lost="Which caterer is booked for {name}?", ghost="What stage is {name} at?",
                      fix="I was wrong about {name}: the stage is {cat}, not {old}."),
             prose="{name} progressed, stage is {cat}."),
        dict(kind="property", folder="Properties", tails=("House", "Court", "Mews"),
             cat=("tenure", ("Freehold", "Leasehold", "Commonhold")),
             place=("district", ("Camden", "Salford", "Leith", "Clifton")),
             person="surveyor", office=("branch", ("North", "Harbour", "Central")), money="asking_price",
             day="completion_date",
             ask=dict(count="How many of our properties are {cat}?", both="Which properties in {place} are {cat}?",
                      span="Which properties have a completion date between {a} and {b}?",
                      money="Which properties have an asking price below {n}?",
                      join="Which properties have a surveyor from the {office} branch?",
                      person="Which properties is {person} the surveyor for?",
                      now="What is the tenure of {name}?", then="What was the tenure of {name} on {day}?",
                      lost="What colour is the front door of {name}?", ghost="What is the tenure of {name}?",
                      fix="Please note {name} is {cat}. We had {old} and that was a mistake."),
             prose="Tenure of {name} is now {cat}."),
    ],
}
DOMAINS["blind"] = json.loads(Path(__file__).with_name("blind.json").read_text())


def label(field):
    return field.replace("_", " ").capitalize()


class World:
    def __init__(self, root, seed, domain, filler=30):
        self.rng, self.d = random.Random(f"{seed}/{domain['kind']}"), domain
        self.root, self.store = root / "vault", root / "store"
        self.questions, self.fixes = [], []
        self.build(filler)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def card(self, rel, title, fields, style, extra=""):
        rows = [(k, v) for k, v in fields if v]
        if style == 0:
            body = "---\n" + "".join(f"{k}: {v}\n" for k, v in rows) + f"---\n# {title}\n\n{extra}\n"
        elif style == 1:
            body = f"# {title}\n\n" + "".join(f"{label(k)}: {v}\n" for k, v in rows) + f"\n{extra}\n"
        else:
            body = f"# {title}\n\n{extra}\n\n## Details\n\n" + "".join(f"- **{label(k)}:** {v}\n" for k, v in rows)
        self.write(rel, body)

    def ask(self, group, query, want=(), avoid=(), abstain=False):
        self.questions.append(dict(group=group, query=query, want=list(want), avoid=list(avoid), exact=None, abstain=abstain))

    def listing(self, group, query, right, names):
        self.questions.append(dict(group=group, query=query, want=right, avoid=[n for n in names if n not in right],
                                   exact=len(right), abstain=False))

    def build(self, filler):
        rng, d = self.rng, self.d
        (cat, cats), (place, places), (office, offices) = d["cat"], d["place"], d["office"]
        people = rng.sample(PEOPLE, 6)
        desk = {p: rng.choice(offices) for p in people}
        heads, codes = rng.sample(HEADS, 13), rng.sample(CODES, 20)
        names = [f"{h} {t}" for h in heads[:4] for t in rng.sample(d["tails"], 2)]
        names += [f"{h} {rng.choice(d['tails'])}" for h in heads[4:12]]
        rows = []
        for i, name in enumerate(names):
            day = date(2026, 1, 1) + timedelta(days=rng.randrange(700))
            rows.append({"name": name, "code": codes[i], cat: rng.choice(cats), place: rng.choice(places),
                         d["person"]: rng.choice(people), d["money"]: rng.randrange(10, 99) * 1000, d["day"]: day.isoformat()})
        for p in people:
            self.card(f"People/{p}.md", p, [("type", "person"), (office, desk[p])], rng.randrange(3), f"{p} joined in 2023.")
        order = rng.sample(range(16), 16)
        moved, conflict, fixed, plain = order[:3], order[3:5], order[5:9], order[9:]
        fields = [cat, place, d["person"], d["money"], d["day"]]
        if rng.random() < 0.34:
            head = [d["kind"].capitalize(), "Code name", *map(label, fields)]
            lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
            lines += ["| " + " | ".join(map(str, [r["name"], r["code"], *(r[f] for f in fields)])) + " |" for r in rows]
            title = f"{d['kind'].capitalize()} register"
            self.write(f"{d['folder']}/{title}.md", f"# {title}\n\n" + "\n".join(lines) + "\n")
        else:
            for r in rows:
                how = rng.randrange(3)
                naming = [("aliases", f"[{r['code']}]"), ("code_name", r["code"]), ("", "")][how]
                extra = f"{r['name']}, also known as {r['code']}, is one of ours." if how == 2 else f"Notes on {r['name']}."
                self.card(f"{d['folder']}/{r['name']}.md", r["name"],
                          [("type", d["kind"]), naming, *((f, r[f]) for f in fields)], rng.randrange(3), extra)
        for i in moved:
            r, old = rows[i], rows[i][cat]
            middle, last = [c for c in cats if c != old]
            first_day, second_day = date(2026, 3, rng.randrange(1, 28)), date(2026, 8, rng.randrange(1, 28))
            for when, value in ((first_day, middle), (second_day, last)):
                self.card(f"Updates/{when} {r['name']}.md", f"{r['name']} update", [("date", when), (cat, value)],
                          rng.choice((0, 0, 1)), d["prose"].format(name=r["name"], cat=value))
            r[cat] = last
            between = first_day + timedelta(days=rng.randrange(20, 90))
            self.ask("as-of", d["ask"]["then"].format(name=r["name"], day=between), [middle], [last, old])
        for i in conflict:
            r, old = rows[i], rows[i][cat]
            new, when = rng.choice([c for c in cats if c != old]), date(2026, 9, 3 + i)
            self.card(f"Updates/{when} {r['name']}.md", f"{r['name']} update", [("date", when), (cat, new)], 0,
                      d["prose"].format(name=r["name"], cat=new))
            r[cat] = new
            self.ask("conflict", d["ask"]["now"].format(name=r["name"]), [new])
        for n, i in enumerate(fixed):
            r, old = rows[i], rows[i][cat]
            new = rng.choice([c for c in cats if c != old])
            self.fixes.append((f"2026-10-0{n + 1}T09:00:00+00:00", d["ask"]["fix"].format(name=r["name"], cat=new, old=old)))
            self.fixes += [(f"2026-10-1{n}T0{k}:00:00+00:00", f"Ask {r['name']} for {thing} before the {label(cat).lower()} review.")
                           for k, thing in enumerate(("a logo", "new photos", "a quote", "the floor plan"))]
            r[cat] = new
            asked = r["code"] if n % 2 else r["name"]
            self.ask("correction", d["ask"]["now"].format(name=asked), [new])
        for i in plain[:4]:
            self.ask("alias", d["ask"]["now"].format(name=rows[i]["code"]), [rows[i][cat], rows[i]["name"]])
        for i in plain:
            if i < 8:
                self.ask("look-alike", d["ask"]["now"].format(name=rows[i]["name"]), [rows[i][cat], rows[i]["name"]],
                         [rows[i ^ 1]["name"]])
        for n in range(filler):
            p, q = rng.sample(people, 2)
            self.write(f"Meetings/Sync {n:02}.md", f"# Sync {n:02}\n\n{p} and {q} talked about the {rng.choice(codes)} offsite, "
                       f"parking at the {rng.choice(offices)} {office} and the {rng.choice(('printer', 'kitchen', 'badge'))} rota.\n")

        def members(test):
            return [r["name"] for r in rows if test(r)]

        for c in rng.sample(cats, 2):
            self.listing("count", d["ask"]["count"].format(cat=c), members(lambda r: r[cat] == c), names)
        for c, where in rng.sample(sorted({(r[cat], r[place]) for r in rows}), 2):
            self.listing("list", d["ask"]["both"].format(cat=c, place=where),
                         members(lambda r: (r[cat], r[place]) == (c, where)), names)
        for _ in range(2):
            a = date(2026, 1, 1) + timedelta(days=rng.randrange(400))
            b = a + timedelta(days=rng.randrange(90, 220))
            self.listing("date range", d["ask"]["span"].format(a=a, b=b),
                         members(lambda r: str(a) <= r[d["day"]] <= str(b)), names)
        cut, below = rng.randrange(40, 75) * 1000 + 500, "below" in d["ask"]["money"]
        self.listing("list", d["ask"]["money"].format(n=cut), members(lambda r: (r[d["money"]] < cut) == below), names)
        bases = sorted(set(desk.values()))
        for where in rng.sample(bases, min(2, len(bases))):
            self.listing("join", d["ask"]["join"].format(office=where), members(lambda r: desk[r[d["person"]]] == where), names)
        for p in rng.sample(people, 2):
            self.listing("join", d["ask"]["person"].format(person=p), members(lambda r: r[d["person"]] == p), names)
        self.ask("abstain", d["ask"]["lost"].format(name=names[0]), abstain=True)
        self.ask("abstain", d["ask"]["ghost"].format(name=f"{heads[12]} {d['tails'][0]}"), abstain=True)

    def serve(self):
        compile_bundle(self.store, "company", [parse_source(f"obsidian:{self.root}")])
        for when, text in self.fixes:
            ledger.capture(ledger.book(self.store), text, source="session", when=when)
        return Server(self.store, local_unsigned=True)


def has(text, words):
    return re.search(rf"(?<!\w){re.escape(words)}(?!\w)", text, re.I) is not None


def judge(q, answer):
    """(the evidence reached the agent, and nothing wrong came with it). A count or list passes when every right name
    is shown, or when the answer states the exact total and says that it cut the list short."""
    if q["abstain"]:
        done = answer.startswith((NO_MATCH, WEAK))
        return done, done
    found = all(has(answer, n) for n in q["want"])
    if q["exact"] is not None:
        stated = re.search(r"^(\d+) of \d+ ", answer, re.M)
        if stated:
            found = int(stated[1]) == q["exact"] and (found or "more not shown" in answer)
        else:
            found = found and bool(q["want"])
    return found, found and not any(has(answer, n) for n in q["avoid"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=sorted(DOMAINS), default="dev")
    parser.add_argument("--seeds", type=int, nargs="+", default=[1, 2, 3, 4])
    parser.add_argument("--max-words", type=int, default=180)
    parser.add_argument("--filler", type=int, default=30)
    parser.add_argument("--show", action="store_true", help="print failing questions with their answers (dev only)")
    args = parser.parse_args()
    if args.show and args.split != "dev":
        parser.error("held-out failures stay hidden so they cannot be tuned on")
    scores, times, words, asked, stated = {}, [], [], [], []
    for seed in args.seeds:
        for domain in DOMAINS[args.split]:
            with tempfile.TemporaryDirectory() as work:
                world = World(Path(work), seed, domain, args.filler)
                server = world.serve()
                server.memory_ask("warm up")
                for q in world.questions:
                    began = time.perf_counter()
                    answer = server.memory_ask(q["query"], max_words=args.max_words)
                    times.append((time.perf_counter() - began) * 1000)
                    words.append(len(answer.split()))
                    found, clean = judge(q, answer)
                    row = scores.setdefault(q["group"], [0, 0, 0])
                    for place, value in enumerate((found, clean, 1)):
                        row[place] += value
                    if q["exact"] is not None and (total := re.search(r"^(\d+) of \d+ ", answer, re.M)):
                        stated.append((int(total[1]) == q["exact"], "ot applied" in answer))
                    asked.append([seed, domain["kind"], q])
                    if args.show and not clean:
                        print(f"--- {q['group']} found={found} want={q['want']}\nQ: {q['query']}\n{answer}\n")
    print(f"split={args.split} seeds={args.seeds} max_words={args.max_words} filler={args.filler}")
    print("| Question type | Evidence shown | Shown, nothing wrong beside it |\n|---|---:|---:|")
    for group, (found, clean, total) in sorted(scores.items()):
        print(f"| {group} | {found}/{total} | {clean}/{total} |")
    total = [sum(column) for column in zip(*scores.values())]
    print(f"| **All** | {total[0]}/{total[2]} | {total[1]}/{total[2]} |")
    wrong = [warned for right, warned in stated if not right]
    print(f"exact totals stated: {len(stated)}, wrong: {len(wrong)}, of which {sum(wrong)} carried a warning")
    times.sort()
    print(f"latency ms p50 {statistics.median(times):.1f} p95 {times[int(len(times) * .95)]:.1f} max {times[-1]:.1f}; "
          f"mean words {statistics.mean(words):.0f}")
    print("question set sha256", hashlib.sha256(json.dumps(asked).encode()).hexdigest()[:16])


if __name__ == "__main__":
    main()
