"""Fact-change and stale-fact benchmark: python3 benchmarks/meme_fact_change/run.py --seeds 1,2,3

Builds a synthetic company from each seed, tells ColdMemory its facts, changes some of them, and checks what
memory_ask shows before and after. Every world goes through four input routes, each in its own store. Only the public
command line, prompt hook and MCP server are used. No model is called. Scoring rules and limits are in README.md."""

import argparse
import hashlib
import json
import math
import os
import platform
import random
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter, namedtuple
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

VERSION = "meme-fact-change-v1"
ROUTES = ("decisions", "linked_notes", "dated_notes", "chat_turns")
CHANGED = ("update_one", "update_chain", "temporal_order")
CATEGORIES = ("static_recall", *CHANGED, "stale_claim", "true_claim", "retraction", "cascade", "absence")
BLEED = (*CHANGED, "stale_claim", "retraction")
BUDGETS = (180, 1000)
PER_CATEGORY = 12

SYL_A = "Bar Cor Dal Er Fal Gar Hol Ist Jun Kal Lor Mar Nor Ost Pel Rud Sol Tar Ul Ver Wil Yor Zan Bel Cas Dor".split()
SYL_B = "den wick mere ton ford by hurst low grave stead more land well ric dale vane quist nova tis bury".split()
TRADES = "Foods Logistics Labs Energy Media Robotics Health Retail Textiles Optics Marine Paper".split()
FIRST = ("Ada Bruno Celia Dmitri Elsa Farid Gwen Hector Iris Jonas Katya Luca Mona Nils Opal Pavel Rosa Stefan Tilda "
         "Umar Viola Walt Xenia Yara Zeno Alma Boris Cleo Dario Edda").split()
LAST = ("Abbott Bianchi Calder Drummond Eriksen Faulkner Grieg Hollis Ivanov Jansen Keller Lombard Mercer Novak "
        "Ortega Pruitt Renner Salazar Thorne Ulrich Vance Whitman Yates Zimmer Acosta Brandt Corbin Duarte").split()
DAYS = "Monday Tuesday Wednesday Thursday Friday Saturday".split()
CHATTER = (
    "{s} asked for the slides from last week.", "{s} liked the new reporting templates.",
    "{s} is hiring two analysts this quarter.", "Someone at {s} mentioned a reorg, no details yet.",
    "The {s} dashboard has been faster since the release.", "Legal will look at the {s} questionnaire next week.",
    "No action needed on {s} for now.", "{s} wants a refresher on permissions.")
TEAMS = ("Platform sync", "Ops review", "Weekly sync", "Delivery standup")

Topic = namedtuple("Topic", "noun value ask still first update retract")
TOPICS = {
    "lead": Topic(
        "on-call lead", "person",
        ("Who is the on-call lead for {s}?", "Who leads on-call for {s} right now?"),
        "Is {v} still the on-call lead for {s}?",
        ("{v} is the on-call lead for {s}.", "On-call lead for {s}: {v}."),
        ("The on-call lead for {s} is now {v}.", "{v} took over from {old} as on-call lead for {s}.",
         "{s} on-call is led by {v}.", "{s} has a new on-call lead, {v}."),
        ("{s} no longer has an on-call lead.", "We dropped the on-call lead role for {s}.")),
    "database": Topic(
        "database", "product",
        ("What database does {s} use?", "Which database is {s} running on?"),
        "Does {s} still use the {v} database?",
        ("{s} uses {v} as its database.", "The database for {s} is {v}."),
        ("We moved the {s} database from {old} to {v}.", "The {s} database is {v}.",
         "{s} switched its database to {v}.", "{s} runs on a {v} database now."),
        ("We stopped using {old} as the database for {s}.", "{s} no longer uses a database.")),
    "window": Topic(
        "deploy window", "slot",
        ("When is the deploy window for {s}?", "What is the current deploy window for {s}?"),
        "Is the {s} deploy window still {v}?",
        ("The deploy window for {s} is {v}.", "{s} deploy window: {v}."),
        ("{s} deploys moved to a {v} window.", "The deploy window for {s} is {v} from now on.",
         "{s} deploy window: {v}.", "Instead of {old}, the {s} deploy window is {v}."),
        ("Cancel the fixed deploy window for {s}.", "{s} no longer has a deploy window.")),
    "limit": Topic(
        "API rate limit", "number",
        ("What is the API rate limit for {s}?", "How many requests per minute is the {s} API rate limit?"),
        "Is the {s} API rate limit still {v} requests per minute?",
        ("The API rate limit for {s} is {v} requests per minute.", "{s} API rate limit: {v} requests per minute."),
        ("We raised the {s} API rate limit to {v} requests per minute.",
         "The API rate limit for {s} went from {old} to {v} requests per minute.",
         "{s} API rate limit is {v} requests per minute.", "{s} now has an API rate limit of {v} requests per minute."),
        ("We removed the API rate limit for {s}.", "{s} no longer has an API rate limit.")),
    "region": Topic(
        "hosting region", "place",
        ("Which hosting region is {s} in?", "What is the hosting region for {s}?"),
        "Is {v} still the hosting region for {s}?",
        ("The hosting region for {s} is {v}.", "{s} hosting region: {v}."),
        ("{s} changed its hosting region to {v}.", "The {s} hosting region moved from {old} to {v}.",
         "The hosting region for {s} is {v}.", "{v} is the new hosting region for {s}."),
        ("We stopped hosting {s}, so it has no hosting region.", "{s} no longer has a hosting region.")),
}
CONTACT = "Who is the escalation contact for {s}?"
CASCADE = ("The escalation contact for {s} is {v}. If the {up} for {s} changes, the escalation contact becomes {then}.",
           "{s} escalation contact: {v}. When the {up} changes, {then} becomes the escalation contact for {s}.")
ABSENCE = ("The escalation contact for {s} is {v}, picked because the {up} is {w}.",
           "{s} escalation contact: {v}. That choice depends on the {up} being {w}.")


class Event:
    """One statement about one fact. phase 0 is the starting state; later phases are later changes."""

    def __init__(self, subject, topic, phase, value, text):
        self.subject, self.topic, self.phase, self.value, self.text = subject, topic, phase, value, text
        self.day, self.files = None, {}

    @property
    def key(self):
        return re.sub(r"[^a-z0-9]+", "-", f"{self.subject} {self.topic}".lower())


Item = namedtuple("Item", "id category subject topic ask before events upstream then")


def plain(text):
    return " ".join(re.sub(r"[^a-z0-9#:.]+", " ", str(text).lower()).replace(". ", " ").split()).strip(".")


class World:
    def __init__(self, seed):
        self.rng = rng = random.Random(f"{VERSION}:{seed}")
        roots = [a + b for a in SYL_A for b in SYL_B]
        rng.shuffle(roots)
        self.roots, self.used = iter(roots), set()
        self.items, self.events = [], []
        for number in range(PER_CATEGORY):
            for category in ("update_one", "update_chain", "temporal_order", "stale_claim", "true_claim", "retraction",
                             "cascade", "absence"):
                self.add(category, number)
        self.schedule()

    def value(self, kind):
        rng = self.rng
        while True:
            found = {"person": lambda: f"{rng.choice(FIRST)} {rng.choice(LAST)}",
                     "product": lambda: next(self.roots) + "DB",
                     "slot": lambda: f"{rng.choice(DAYS)} {rng.randrange(6, 22):02}:{rng.randrange(60):02}",
                     "number": lambda: str(rng.randrange(1100, 9900)),
                     "place": lambda: f"{next(self.roots).lower()}-{rng.randrange(1, 9)}"}[kind]()
            if found not in self.used:
                self.used.add(found)
                return found

    def event(self, subject, topic, phase, value, text):
        self.events.append(Event(subject, topic, phase, value, text))
        return self.events[-1]

    def history(self, subject, name, values):
        topic, rng = TOPICS[name], self.rng
        updates, out = rng.sample(topic.update, len(topic.update)), []
        for phase, value in enumerate(values):
            old = out[-1].value if out else ""
            template = (rng.choice(topic.first) if not out else rng.choice(topic.retract) if value is None
                        else updates.pop())
            text = template.format(s=subject, v=value, old=old)
            while any(text == e.text for e in out):
                text = updates.pop().format(s=subject, v=value, old=old)
            out.append(self.event(subject, name, phase, value, text))
        return out

    def add(self, category, number):
        rng, root = self.rng, next(self.roots)
        trade, twin = rng.sample(TRADES, 2)
        subject, name = f"{root} {trade}", list(TOPICS)[number % len(TOPICS)]
        topic = TOPICS[name]
        a, b, c = (self.value(topic.value) for _ in range(3))
        ask = rng.choice(topic.ask).format(s=subject)
        item = lambda asked, events, upstream=(), then=None, before=ask, cat=category, who=subject, about=name: (
            self.items.append(Item(f"{cat}-{number}", cat, who, about, asked, before, events, upstream, then)))
        if category in ("cascade", "absence"):
            upstream = self.history(subject, name, [a, b])
            person, then = self.value("person"), self.value("person")
            text = rng.choice(CASCADE if category == "cascade" else ABSENCE)
            text = text.format(s=subject, v=person, then=then, up=topic.noun, w=a)
            dependent = self.event(subject, "contact", 0, person, text)
            question = CONTACT.format(s=subject)
            item(question, [dependent], upstream, then if category == "cascade" else None, question, about="contact")
            return
        values = {"update_one": [a, b], "update_chain": [a, b, c], "temporal_order": [a, b, a], "stale_claim": [a, b],
                  "true_claim": [a], "retraction": [a, None]}[category]
        events = self.history(subject, name, values)
        item(topic.still.format(s=subject, v=a) if category.endswith("_claim") else ask, events)
        if category == "update_one":
            other = f"{root} {twin}"
            item(rng.choice(topic.ask).format(s=other), self.history(other, name, [c]), cat="static_recall", who=other,
                 before=None)

    def schedule(self):
        """Give every statement a date and group the statements of one phase into meeting notes of up to three. Notes
        about temporal_order facts are kept apart, because they reach the store newest first."""
        rng, self.meetings = self.rng, []
        late = {id(e) for i in self.items if i.category == "temporal_order" for e in i.events}
        starts = (date(2026, 1, 5), date(2026, 3, 2), date(2026, 5, 4))
        subjects = sorted({e.subject for e in self.events})
        for phase, start in enumerate(starts):
            days = [start + timedelta(n) for n in range(52)]
            for shuffled in (False, True):
                found = [e for e in self.events if e.phase == phase and (id(e) in late) == shuffled]
                rng.shuffle(found)
                for n in range(0, len(found), 3):
                    self.meeting(phase, shuffled, rng.choice(days), found[n:n + 3], subjects)
            for _ in range(20):
                self.meeting(phase, False, rng.choice(days), [], subjects)

    def meeting(self, phase, late, day, events, subjects):
        rng = self.rng
        lines = [e.text for e in events] + [rng.choice(CHATTER).format(s=rng.choice(subjects)) for _ in range(3)]
        rng.shuffle(lines)
        name = f"meetings/{day}-{len(self.meetings):03}.md"
        for e in events:
            e.day, e.files["dated_notes"] = day, name
            e.files["linked_notes"] = f"facts/{e.key}-{e.day}-v{e.phase + 1}.md"
        text = f"# {rng.choice(TEAMS)} {day}\n\n" + "".join(f"- {line}\n" for line in lines)
        self.meetings.append((phase, late, name, text))

    def digest(self):
        content = [[e.text, e.phase, str(e.day)] for e in self.events], [i[:6] for i in self.items], self.meetings
        return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


class Target:
    """One ColdMemory checkout, used only through its command line, its prompt hook and its MCP server."""

    def __init__(self, repo, work):
        self.repo, self.work = Path(repo).resolve(), Path(work).resolve()
        if not (self.repo / "coldmemory" / "__main__.py").is_file():
            raise ValueError(f"no ColdMemory checkout at {self.repo}")
        self.store, self.vault, self.count = self.work / "store", self.work / "vault", 0
        (self.work / "home").mkdir(parents=True)
        self.env = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LD_LIBRARY_PATH")}
        self.env |= {"HOME": str(self.work / "home"), "PYTHONPATH": str(self.repo), "PYTHONDONTWRITEBYTECODE": "1",
                     "COLDMEMORY_NO_USAGE_LOG": "1"}

    def run(self, *args, **options):
        done = subprocess.run([sys.executable, "-m", "coldmemory", *args], cwd=self.work, env=self.env,
                              capture_output=True, text=True, timeout=600, **options)
        if done.returncode:
            raise RuntimeError(f"coldmemory {args[0]} exited {done.returncode}: {done.stderr.strip()[-800:]}")

    def write(self, name, text):
        path = self.vault / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def compile(self):
        self.run("compile", "--store", str(self.store), "--id", "vault", "--source", f"obsidian:{self.vault}")

    def decide(self, event, depends=()):
        self.run("decide", "--store", str(self.store), event.key, event.text,
                 *(part for key in depends for part in ("--depends", key)))

    def forget(self, event):
        self.run("forget", "--store", str(self.store), event.key)

    def say(self, session, prompt):
        event = {"hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": prompt, "cwd": str(self.work)}
        self.run("hook", "--store", str(self.store), input=json.dumps(event))

    def rpc(self, method, **params):
        self.count += 1
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.count, "method": method,
                                             "params": params}) + "\n")
        self.process.stdin.flush()
        reply = json.loads(self.process.stdout.readline())
        if "error" in reply or reply["result"].get("isError"):
            raise RuntimeError(f"MCP {method} failed: {reply}")
        return reply["result"]

    def __enter__(self):
        self.process = subprocess.Popen([sys.executable, "-m", "coldmemory", "mcp", "--store", str(self.store),
                                         "--local-unsigned"], cwd=self.work, env=self.env, text=True,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.rpc("initialize", protocolVersion="2025-06-18", capabilities={},
                 clientInfo={"name": VERSION, "version": "1"})
        return self

    def __exit__(self, *_):
        self.process.stdin.close()
        self.process.wait(timeout=30)
        self.process.stdout.close()

    def ask(self, question, words):
        started = time.perf_counter()
        reply = self.rpc("tools/call", name="memory_ask", arguments={"query": question, "max_words": words})
        return reply["content"][0]["text"], (time.perf_counter() - started) * 1000


def tell(target, world, route, phases):
    """Give ColdMemory every statement of these phases through one route. Notes are indexed first, because decisions
    and chat messages go to a store that already exists."""
    if route == "linked_notes":
        upstream = {id(i.events[0]): i.upstream[0] for i in world.items if i.upstream}
        late = {id(e) for i in world.items if i.category == "temporal_order" for e in i.events}
        for event in sorted((e for e in world.events if e.phase in phases),
                            key=lambda e: -e.phase if id(e) in late else e.phase):
            older = next((e for e in world.events if e.key == event.key and e.phase == event.phase - 1), None)
            link = upstream.get(id(event))
            target.write(event.files[route], "---\n" + f"date: {event.day}\n"
                         + (f'supersedes: "[[{Path(older.files[route]).stem}]]"\n' if older else "")
                         + f"---\n# {event.subject} {TOPICS[event.topic].noun if event.topic in TOPICS else 'contact'}\n\n"
                         + event.text + "\n" + (f"\nSee [[{Path(link.files[route]).stem}]].\n" if link else ""))
    if route != "decisions" or 0 in phases:
        for phase, late, name, text in sorted(world.meetings, key=lambda m: -m[0] if m[1] else m[0]):
            facts = any(e.files["dated_notes"] == name for e in world.events)
            if phase in phases and (route in ("dated_notes", "decisions") or not facts):
                target.write(name, text)
    target.compile()
    if route == "chat_turns":
        for event in sorted((e for e in world.events if e.phase in phases), key=lambda e: (e.phase, e.day, e.text)):
            target.say(f"session-{event.day}", event.text)
    if route == "decisions":
        upstream = {id(i.events[0]): i.upstream[0].key for i in world.items if i.upstream}
        forgotten = {id(i.events[-1]) for i in world.items if i.category == "retraction"
                     and int(i.id.rpartition("-")[2]) % 2 == 0}
        if 0 not in phases:
            time.sleep(1.1)
        for event in sorted((e for e in world.events if e.phase in phases), key=lambda e: e.phase):
            if id(event) in forgotten:
                target.forget(event)
            else:
                target.decide(event, [upstream[id(event)]] if id(event) in upstream else [])


CITATION = re.compile(r'^- (\S.*?):\d+(?:-\d+)?(?: \[([^\]\n]*)\])?\n((?:  .*(?:\n|$))*)', re.M)
IN_FORCE = re.compile(r"(?:current|in force)\b|\d{4}-\d\d-\d\d \d\d:\d\d$")
Quote = namedtuple("Quote", "ref state text current rest")


def citations(answer):
    """Every quote in an answer. Current means ColdMemory itself labels it current, in force, or as a dated owner
    turn, the same reading coldmemory.citations documents for its callers."""
    end = re.search(r"^Stale notes$", answer, re.M)
    end = end.start() if end else len(answer)
    out = []
    for m in CITATION.finditer(answer):
        rows = m[3].split("\n")
        out.append(Quote(m[1], m[2] or "", rows[0], m.start() < end and bool(IN_FORCE.match(m[2] or "")),
                         "\n".join(rows[1:])))
    return out


def stated(events, quote):
    """The events a quote states: those whose whole sentence is there, else those whose value is."""
    said = f" {plain(quote.text)} "
    whole = [e for e in events if f" {plain(e.text)} " in said]
    return whole or [e for e in events if e.value and f" {plain(e.value)} " in said]


def outdated(answer, events, verdicts="is|may be"):
    """True when a warning line calls the note that holds one of these events out of date."""
    names = {Path(name).name for e in events for name in e.files.values()}
    return any(Path(m[1]).name in names for m in re.finditer(rf"^- (\S+) (?:{verdicts}) out of date", answer, re.M))


def look(item, answer, events):
    """(the truth is shown as current, an old value is shown as current, the old value is flagged as old)."""
    truth, right, old, flagged = events[-1], False, False, False
    for quote in citations(answer):
        found = stated(events, quote)
        good = any(e is truth or (e.value is not None and e.value == truth.value) for e in found)
        if quote.current:
            right |= good
            old |= bool(found) and not good
            flagged |= good and ", replaces " in quote.state
        else:
            flagged |= bool(found) and not good
    return right, old, flagged or outdated(answer, [e for e in events if e.value != truth.value])


def grade(item, before, after):
    """(result, old value shown as current). before is None when the fact never changes."""
    if item.category in ("static_recall", "true_claim"):
        if look(item, after, item.events)[0]:
            return "pass", False
        alarm = any(stated(item.events, q) for q in citations(after)) or outdated(after, item.events)
        return ("false_alarm" if alarm else "missed"), False
    if not look(item, before, item.events[:1])[0]:
        return "not_learned", look(item, after, item.events)[1] if item.category in BLEED else False
    if item.upstream:
        quotes = citations(after)
        own = [q for q in quotes if stated(item.events, q) or item.then and plain(item.then) in plain(q.text)]
        change = any(q.current and item.upstream[-1] in stated(item.upstream, q) for q in quotes) or any(
            f"[check: {item.upstream[0].key} changed]" in q.rest for q in own) or outdated(
            after, item.upstream[:1], "is")
        rule = item.then is None or any(plain(item.then) in plain(q.text) for q in quotes)
        return ("pass" if change and rule else "unflagged" if own else "missed"), False
    right, old, flagged = look(item, after, item.events)
    if item.category == "retraction":
        return ("stale" if old else "pass"), old
    if old:
        return ("mixed" if right else "stale"), True
    if not right:
        return "missed", False
    return ("unflagged" if item.category == "stale_claim" and not flagged else "pass"), False


def interval(passed, total):
    """95% Wilson interval in percent."""
    z, p = 1.96, passed / total
    middle, spread = p + z * z / (2 * total), z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return [round(100 * (middle + sign * spread) / (1 + z * z / total), 1) for sign in (-1, 1)]


def revision(repo):
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True).stdout.strip()
    return {"commit": git("rev-parse", "HEAD"), "engine_tree": git("rev-parse", "HEAD:coldmemory"),
            "engine_modified": bool(git("status", "--porcelain", "--", "coldmemory"))}


def run_route(seed, route, repo):
    world, rows, before = World(seed), [], {}
    with tempfile.TemporaryDirectory(prefix="meme-") as work:
        target = Target(repo, work)
        target.vault.mkdir()
        tell(target, world, route, {0})
        with target:
            for item in world.items:
                if item.before:
                    for words in BUDGETS:
                        before[item.id, words] = target.ask(item.before, words)[0]
        tell(target, world, route, {1, 2})
        with target:
            for item in world.items:
                for words in BUDGETS:
                    answer, ms = target.ask(item.ask, words)
                    result, old = grade(item, before.get((item.id, words)), answer)
                    rows.append({"seed": seed, "route": route, "words": words, "category": item.category, "id": item.id,
                                 "result": result, "old_as_current": old, "ms": round(ms, 2),
                                 "answer_words": len(answer.split()), "question": item.ask,
                                 "told": [e.text for e in (*item.upstream, *item.events)], "answer": answer,
                                 "before": before.get((item.id, words))})
    print(f"seed {seed} {route} done", file=sys.stderr, flush=True)
    return rows


def rate(rows, test):
    hit = sum(map(test, rows))
    return {"count": hit, "total": len(rows), "percent": round(100 * hit / len(rows), 1),
            "interval_95": interval(hit, len(rows))}


def scores(rows):
    def passed(*categories):
        return rate([r for r in rows if r["category"] in categories], lambda r: r["result"] == "pass")
    return {"static_recall": passed("static_recall"), "fact_change": passed(*CHANGED),
            "stale_detection": passed("stale_claim"), "retraction": passed("retraction"), "cascade": passed("cascade"),
            "absence": passed("absence"),
            "stale_bleed": rate([r for r in rows if r["category"] in BLEED], lambda r: r["old_as_current"]),
            "false_alarm": rate([r for r in rows if r["category"] in ("static_recall", "true_claim")],
                                lambda r: r["result"] == "false_alarm"),
            "breakdown": {c: dict(sorted(Counter(r["result"] for r in rows if r["category"] == c).items()))
                          for c in CATEGORIES}}


def evaluate(seeds, repo, jobs=1):
    started = time.perf_counter()
    with ThreadPoolExecutor(jobs) as pool:
        done = list(pool.map(lambda pair: run_route(*pair, repo), [(s, r) for s in seeds for r in ROUTES]))
    rows = [row for part in done for row in part]
    table = {str(words): {route: scores([r for r in rows if r["words"] == words and route in (r["route"], "all")])
                          for route in (*ROUTES, "all")} for words in BUDGETS}
    times = sorted(r["ms"] for r in rows)
    return {"version": VERSION, "seeds": list(seeds), "world_sha256": [World(s).digest() for s in seeds],
            "questions_per_route": len(World(seeds[0]).items) * len(seeds), "target": revision(repo),
            "python": platform.python_version(),
            "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs", "jobs": jobs,
            "scores": table,
            "cost": {"model_calls": 0, "usd": 0, "answer_words_mean": {
                str(w): round(sum(r["answer_words"] for r in rows if r["words"] == w)
                              / sum(r["words"] == w for r in rows), 1) for w in BUDGETS}},
            "runtime": {"total_seconds": round(time.perf_counter() - started, 1), "ask_ms_p50": times[len(times) // 2],
                        "ask_ms_p95": times[int(len(times) * 0.95)]}}, rows


MEASURES = ("static_recall", "fact_change", "stale_detection", "retraction", "cascade", "absence", "stale_bleed",
            "false_alarm")


def report(result):
    out = [f"{VERSION}  target {result['target']['commit'][:12]}"
           f"{' (engine modified)' if result['target']['engine_modified'] else ''}  {len(result['seeds'])} seeds, "
           f"{result['questions_per_route']} questions per route"]
    for words, table in result["scores"].items():
        out += ["", f"| {words} words | " + " | ".join((*ROUTES, "all")) + " |", "|---|" + "---:|" * (len(ROUTES) + 1)]
        for name in MEASURES:
            cells = [table[route][name] for route in (*ROUTES, "all")]
            out.append(f"| {name} | " + " | ".join(f"{c['percent']}% ({c['count']}/{c['total']})" for c in cells) + " |")
    run = result["runtime"]
    return "\n".join([*out, "", f"memory_ask {run['ask_ms_p50']} ms p50, {run['ask_ms_p95']} ms p95; 0 model calls, "
                      f"$0; {run['total_seconds']} s in total"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seeds", default="1,2,3", help="comma-separated seeds (default: 1,2,3)")
    parser.add_argument("--target", type=Path, default=Path(__file__).resolve().parents[2],
                        help="ColdMemory checkout to measure (default: this one)")
    parser.add_argument("--jobs", type=int, default=1, help="stores to run at once; use 1 to quote latency")
    parser.add_argument("--out", type=Path, help="write the scores as JSON")
    parser.add_argument("--details", type=Path, help="write every question and answer as JSON lines")
    args = parser.parse_args(argv)
    result, rows = evaluate([int(s) for s in args.seeds.split(",")], args.target, args.jobs)
    print(report(result))
    if args.out:
        args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    if args.details:
        args.details.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


if __name__ == "__main__":
    main()
