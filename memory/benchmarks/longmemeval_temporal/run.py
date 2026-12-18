"""LongMemEval-style benchmark: temporal reasoning, multi-session aggregation and honest abstention.

A seeded generator writes a vault of dated session notes (one Obsidian daily note per day) and 300 questions
whose gold evidence comes from the generated facts. The real ColdMemory engine (the disk engine the MCP server
uses) answers each question. No model is called and nothing costs money.

Scoring is about what ColdMemory puts in front of the model:
- temporal and aggregation: correct when the answer shows every gold evidence string (values and the session
  dates that the dated note paths carry), so a model reading it can work the answer out;
- abstention: correct when the answer is the clean NO_MATCH refusal. A "Weak match" answer is a hedged false
  answer; a "Verified Sources" answer without the weak flag is a confident false answer.
Control questions ask for the near-miss facts that do exist, so a gate that refuses everything scores badly.

    python3 benchmarks/longmemeval_temporal/run.py [--seed 7] [--json out.json] [--show-failures]
"""

import argparse
import json
import random
import statistics
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from coldmemory import cartridge_spec as spec  # noqa: E402
from coldmemory.ingest import Source  # noqa: E402
from coldmemory.multihop_retriever import DiskEngine  # noqa: E402
from coldmemory.verifier import NO_MATCH, WEAK  # noqa: E402

START = date(2026, 1, 5)
SPAN_DAYS = 340
PER_KIND = 100

SYLLABLES = "ka lo mi ru ze to va ne sa po li da fe gu ri mo".split()
FIRST = ("Alice Priya Marcus Hana Diego Leila Tomas Ingrid Kofi Mei Rafael Sana Oskar Yusuf Greta Nadia Felix Amara "
         "Jonas Lucia Ravi Elena Hugo Zara Malik Ines Pavel Chloe Andre Noor").split()
LAST = ("Okafor Lindqvist Moreau Tanaka Alvarez Haddad Novak Brennan Osei Chen Duarte Rahman Berg Kaya Fischer "
        "Petrov Laurent Mensah Varga Silva").split()
COMPANY = ("Acme Corp|Birchwood Labs|Cobalt Freight|Dunmore Health|Elmstone Bank|Fernhill Media|Granite Works|"
           "Harbor Logistics|Ironleaf Foods|Juniper Retail|Kestrel Energy|Lumen Optics|Marlow Insurance|"
           "Northgate Realty|Oakline Studios|Pinecrest Hotels|Quarry Analytics|Redwood Legal|Saltmarsh Shipping|"
           "Tidewater Farms|Umber Robotics|Vantage Dental|Willowby Schools|Yarrow Pharma|Zephyr Airlines").split("|")
TEAMS = ("Atlas Beacon Comet Delta Ember Falcon Glacier Horizon Indigo Jade Kepler Lantern Meteor Nova Orbit Pioneer "
         "Quartz Ridge Summit Tundra").split()
SETTINGS = {
    "database": "Postgres MySQL SQLite CockroachDB DynamoDB MongoDB".split(),
    "CI provider": ["GitHub Actions", "CircleCI", "Buildkite", "Jenkins", "GitLab CI", "Drone"],
    "message queue": "RabbitMQ Kafka SQS NATS Redis-Streams Pulsar".split(),
    "auth provider": "Auth0 Okta Clerk Cognito Keycloak Firebase-Auth".split(),
    "hosting region": "us-east-1 eu-west-1 ap-south-1 us-west-2 eu-central-1 ca-central-1".split(),
    "frontend framework": "React Vue Svelte Angular SolidJS Qwik".split(),
}
EVENTS = ["kickoff meeting", "design review", "security audit", "beta launch", "pricing change", "public launch",
          "contract signing", "data migration", "load test", "first customer demo"]
PERSON_FACTS = {"home address": lambda r: f"{r.randint(10, 990)} {r.choice(['Elm', 'Cedar', 'Lake', 'Hill', 'Mill'])} "
                                          f"{r.choice(['Street', 'Road', 'Lane', 'Avenue'])}",
                "phone number": lambda r: f"555-{r.randint(1000, 9999)}",
                "birthday": lambda r: f"{r.choice(['March', 'June', 'August', 'October'])} {r.randint(1, 28)}",
                "employee ID": lambda r: f"EMP-{r.randint(10000, 99999)}",
                "emergency contact": lambda r: f"{r.choice(FIRST)} at 555-{r.randint(1000, 9999)}",
                "t-shirt size": lambda r: r.choice(["small", "medium", "large", "XL"])}
CLIENT_FACTS = {"discount": lambda r: f"{r.choice([5, 10, 12, 15, 20, 25])}% discount",
                "phone number": lambda r: f"555-{r.randint(1000, 9999)}",
                "billing contact": lambda r: f"{r.choice(FIRST)} {r.choice(LAST)}",
                "renewal date": lambda r: f"{r.choice(['May', 'July', 'September', 'December'])} {r.randint(1, 28)}",
                "contract value": lambda r: f"${r.randint(12, 480)},000 per year",
                "support tier": lambda r: r.choice(["Gold", "Silver", "Platinum", "Bronze"]) + " support tier"}
FILLER = ["Quick sync, nothing blocking.", "Reviewed open pull requests and triaged two bugs.",
          "Coffee chat about the roadmap; no decisions.", "Updated the onboarding checklist.",
          "Spent the afternoon on test flakiness.", "Talked through hiring plans for next quarter.",
          "Cleaned up stale branches in the repo.", "Paired on the release notes draft."]

Q_BEFORE = ["What did {e} use for its {a} before switching to {new}?",
            "Before the move to {new}, which {a} was {e} on?",
            "What was the {a} for {e} prior to {new}?"]
Q_BETWEEN = ["How many days passed between the {e} {x} and the {e} {y}?",
             "How long was it from the {e} {x} to the {e} {y}?",
             "How many days separate the {e} {x} and {e} {y}?"]
Q_LATER = ["Which came later for {e}: the {x} or the {y}?",
           "Did the {e} {x} happen after the {e} {y}?",
           "For {e}, which was more recent, the {x} or the {y}?"]
Q_CLIENTS = ["List all the clients the {t} team onboarded in {m}.",
             "Which clients did the {t} team onboard during {m}?",
             "Who were the new clients the {t} team brought on in {m}?"]
Q_SPEND = ["How much did we spend in total across the {e} GPU runs?",
           "What was the total cost of all {e} GPU runs?",
           "Add up the {e} GPU run costs: what did they come to?"]
Q_PERSON = ["What is {p}'s {f}?", "Do we have {p}'s {f} on file?", "Remind me of {p}'s {f}."]
Q_CLIENT = ["What {f} did we give {c}?", "What is the {f} for {c}?", "Remind me what {f} {c} has."]


class World:
    def __init__(self, seed):
        self.r = random.Random(seed)
        self.days = {}
        self.questions = []
        self.used = set()

    def name(self):
        while True:
            n = "".join(self.r.choice(SYLLABLES) for _ in range(3)).capitalize()
            if n not in self.used:
                self.used.add(n)
                return n

    def day(self, lo=0, hi=SPAN_DAYS):
        return START + timedelta(days=self.r.randint(lo, hi))

    def say(self, when, line):
        self.days.setdefault(when, []).append(line)

    def ask(self, kind, sub, text, gold, **extra):
        self.questions.append({"id": f"{kind}-{len(self.questions):03d}", "kind": kind, "sub": sub, "q": text,
                               "gold": gold, **extra})

    def temporal(self):
        for i in range(PER_KIND):
            e, sub = f"Project {self.name()}", ("before", "between", "later")[i % 3]
            if sub == "before":
                a = self.r.choice(sorted(SETTINGS))
                old, new = self.r.sample(SETTINGS[a], 2)
                d1 = self.day(0, SPAN_DAYS - 60)
                d2 = d1 + timedelta(days=self.r.randint(20, 59))
                self.say(d1, f"Decision: {e} will use {old} as its {a}.")
                self.say(d2, f"{e} switched its {a} to {new} today.")
                self.ask("temporal", sub, self.r.choice(Q_BEFORE).format(e=e, a=a, new=new), [old])
            else:
                x, y = self.r.sample(EVENTS, 2)
                d1, d2 = sorted(self.r.sample(range(SPAN_DAYS), 2))
                d1, d2 = START + timedelta(days=d1), START + timedelta(days=d2)
                self.say(d1, f"The {e} {x} took place today.")
                self.say(d2, f"We held the {e} {y} today.")
                tmpl = Q_BETWEEN if sub == "between" else Q_LATER
                if self.r.random() < 0.5:
                    x, y = y, x
                self.ask("temporal", sub, self.r.choice(tmpl).format(e=e, x=x, y=y),
                         [d1.isoformat(), d2.isoformat()], days=(d2 - d1).days)

    def aggregation(self):
        slots = [(t, m) for t in TEAMS for m in range(2, 12)]
        self.r.shuffle(slots)
        taken, before = set(), set()
        for i in range(PER_KIND):
            if i % 2 == 0:
                t, month = next(s for s in slots if s not in taken | before and (s[0], s[1] - 1) not in taken)
                taken.add((t, month))
                before.add((t, month - 1))
                first = date(2026, month, 1)
                names = [f"{self.name()} {self.r.choice(['Labs', 'Group', 'Co', 'Systems', 'Partners'])}"
                         for _ in range(self.r.randint(3, 5))]
                for n in names:
                    self.say(first + timedelta(days=self.r.randint(0, 27)), f"The {t} team onboarded {n} as a new client.")
                other = f"{self.name()} Holdings"
                self.say(date(2026, month - 1, self.r.randint(1, 28)), f"The {t} team onboarded {other} as a new client.")
                m = first.strftime("%B %Y")
                self.ask("aggregation", "clients", self.r.choice(Q_CLIENTS).format(t=t, m=m), names, distractors=[other])
            else:
                e = f"Model {self.name()}"
                costs = [f"${self.r.randint(2, 95) * 40:,}" for _ in range(self.r.randint(2, 4))]
                for n, c in enumerate(costs, 1):
                    self.say(self.day(), f"{e} GPU run {n} finished; it cost {c}.")
                self.ask("aggregation", "spend", self.r.choice(Q_SPEND).format(e=e), costs)

    def abstention(self):
        for i in range(PER_KIND):
            if i % 2 == 0:
                p1 = f"{self.r.choice(FIRST)} {self.name()}"
                p2 = f"{p1.split()[0] if self.r.random() < 0.3 else self.r.choice(FIRST)} {self.name()}"
                f_asked, f_other = self.r.sample(sorted(PERSON_FACTS), 2)
                v1, v2 = PERSON_FACTS[f_asked](self.r), PERSON_FACTS[f_other](self.r)
                self.say(self.day(), f"{p1}'s {f_asked} is {v1}.")
                self.say(self.day(), f"{p2}'s {f_other} is {v2}.")
                self.ask("abstention", "person", self.r.choice(Q_PERSON).format(p=p2, f=f_asked), [])
                self.ask("control", "person", self.r.choice(Q_PERSON).format(p=p1, f=f_asked), [v1])
            else:
                c1, c2 = f"{self.name()} {self.r.choice(COMPANY)}", f"{self.name()} {self.r.choice(COMPANY)}"
                f_asked, f_other = self.r.sample(sorted(CLIENT_FACTS), 2)
                v1, v2 = CLIENT_FACTS[f_asked](self.r), CLIENT_FACTS[f_other](self.r)
                self.say(self.day(), f"We agreed {c1}'s {f_asked} is {v1}.")
                self.say(self.day(), f"{c2}'s {f_other} is {v2}.")
                self.ask("abstention", "client", self.r.choice(Q_CLIENT).format(c=c2, f=f_asked), [])
                self.ask("control", "client", self.r.choice(Q_CLIENT).format(c=c1, f=f_asked), [v1])

    def write(self, root):
        for n in range(0, SPAN_DAYS + 1, 3):
            self.say(START + timedelta(days=n), self.r.choice(FILLER))
        for when, lines in sorted(self.days.items()):
            self.r.shuffle(lines)
            body = "\n".join(f"- {line}" for line in lines)
            (root / f"{when.isoformat()}.md").write_text(
                f"---\ndate: {when.isoformat()}\n---\n# Session {when.isoformat()}\n\n{body}\n", encoding="utf-8")


def build(seed):
    world = World(seed)
    world.temporal()
    world.aggregation()
    world.abstention()
    return world


def grade(question, answer):
    refused = answer.startswith(NO_MATCH)
    text = answer.lower()
    if question["kind"] == "abstention":
        return {"correct": refused, "false_answer": not refused, "confident_false": not refused and WEAK not in answer}
    found = [g for g in question["gold"] if g.lower() in text]
    row = {"correct": len(found) == len(question["gold"]), "recall": len(found) / len(question["gold"])}
    if question.get("distractors"):
        row["leaked"] = sum(d.lower() in text for d in question["distractors"])
    return row


def run(seed, show_failures=False):
    world = build(seed)
    with tempfile.TemporaryDirectory() as tmp:
        notes = Path(tmp) / "sessions"
        notes.mkdir()
        world.write(notes)
        t0 = time.perf_counter()
        engine = DiskEngine(spec.compile_bundle(Path(tmp) / "store", "sessions",
                                                [Source("obsidian", "sessions", str(notes))]))
        engine.ask("warm up the index")
        build_ms = (time.perf_counter() - t0) * 1000
        rows = []
        for q in world.questions:
            t = time.perf_counter()
            answer = engine.ask(q["q"])
            rows.append({**q, **grade(q, answer), "ms": (time.perf_counter() - t) * 1000, "answer": answer})
    return summarize(rows, seed, len(world.days), build_ms, show_failures)


def summarize(rows, seed, notes, build_ms, show_failures):
    out = {"seed": seed, "notes": notes, "index_build_ms": round(build_ms), "categories": {}}
    for kind in ("temporal", "aggregation", "abstention", "control"):
        group = [r for r in rows if r["kind"] == kind]
        cat = {"n": len(group), "accuracy": round(sum(r["correct"] for r in group) / len(group), 3), "by_sub": {}}
        for sub in sorted({r["sub"] for r in group}):
            part = [r for r in group if r["sub"] == sub]
            cat["by_sub"][sub] = round(sum(r["correct"] for r in part) / len(part), 3)
        if kind == "abstention":
            cat["false_answer_rate"] = round(sum(r["false_answer"] for r in group) / len(group), 3)
            cat["confident_false_rate"] = round(sum(r["confident_false"] for r in group) / len(group), 3)
        else:
            cat["evidence_recall"] = round(statistics.mean(r["recall"] for r in group), 3)
        if kind == "aggregation":
            cat["distractor_leak_rate"] = round(sum(r.get("leaked", 0) > 0 for r in group if "leaked" in r)
                                                / sum("leaked" in r for r in group), 3)
        out["categories"][kind] = cat
    scored = [r for r in rows if r["kind"] != "control"]
    out["overall_accuracy"] = round(sum(r["correct"] for r in scored) / len(scored), 3)
    ms = sorted(r["ms"] for r in rows)
    out["latency_ms"] = {"p50": round(ms[len(ms) // 2], 1), "p95": round(ms[int(len(ms) * 0.95)], 1),
                         "mean": round(statistics.mean(ms), 1)}
    if show_failures:
        out["failures"] = [{k: r[k] for k in ("id", "q", "gold", "answer")} for r in rows if not r["correct"]]
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--json", help="write the full result here")
    parser.add_argument("--show-failures", action="store_true")
    args = parser.parse_args(argv)
    result = run(args.seed, args.show_failures)
    text = json.dumps(result, indent=2)
    if args.json:
        Path(args.json).write_text(text + "\n", encoding="utf-8")
    print(text if args.show_failures else json.dumps({k: v for k, v in result.items() if k != "failures"}, indent=2))


if __name__ == "__main__":
    main()
