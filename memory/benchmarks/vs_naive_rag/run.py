"""ColdMemory vs naive BM25 chunk RAG vs raw full-context dump.

python3 benchmarks/vs_naive_rag/run.py [--out DIR] [--seed N] [--input-price USD_PER_MTOK]

Four generated multi-month vaults, 400 questions in 5 slices, three arms on the same files and questions.
CPU and stdlib only: no model calls, no API key, no cost. Scoring checks what evidence reaches the agent.
"""

import argparse
import json
import math
import random
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from coldmemory.bench_v1 import Bm25, _documents, _present, _rank, _windows, cold_answer, full_pack, tokens  # noqa: E402
from coldmemory.benchmark import Client  # noqa: E402
from coldmemory.cartridge_spec import compile_bundle  # noqa: E402
from coldmemory.ingest import parse_source  # noqa: E402
from coldmemory.verifier import NO_MATCH, WEAK, terms  # noqa: E402

SEED = 7
TOP_K = 5
BRIEF_WORDS = 180
INPUT_PRICE = 4.0
PER_SLICE = 20
SLICES = ("exact", "updated", "retracted", "rules", "abstain")
SLICE_NAMES = {"exact": "Exact fact recall (needle)", "updated": "Updated / superseded facts",
               "retracted": "Retracted policies", "rules": "Standing owner rules",
               "abstain": "Near-miss unanswerable (abstain)"}
ARMS = ("ColdMemory", "Naive BM25 top-5", "Raw full dump")
PEOPLE = ("Mirela Okafor|Ravi Lindqvist|Ines Moreau|Tomasz Petrov|Aiko Tanaka|Bruno Silva|Chidi Adeyemi|"
          "Dana Novak|Esme Haddad|Farid Kowalski|Greta Byrne|Hugo Castillo|Ilse Duarte|Jonah Eriksen").split("|")
WEEKDAYS = "Monday Tuesday Wednesday Thursday Friday".split()
MONTHS = range(3, 10)

# Each domain: entity words, a needle fact (asked kind, sibling kind, never-written kind), four updated
# attributes, four retractable offers, four standing rules and filler sentences. {e} entity, {v} value,
# {p} person, {d} date.
DOMAINS = {
    "software-eng": {
        "folder": "Services", "ghosts": ("Planner", "Uploader"),
        "first": "Amber Basalt Cinder Ember Garnet Harbor Indigo Juniper Lumen Marlin".split(),
        "second": "Router Ledger Gateway Indexer Scheduler Mailer Broker Relay".split(),
        "needle": ("The {k} health check for {e} listens on port {v}.",
                   "Which port does the {k} health check for {e} listen on?", ("staging", "production", "canary"),
                   lambda r: str(r.randint(8000, 8999))),
        "updates": (("on-call owner", lambda r: r.choice(PEOPLE)), ("release day", lambda r: r.choice(WEEKDAYS)),
                    ("error budget", lambda r: f"{r.randint(10, 90)} minutes per month"),
                    ("log retention", lambda r: f"{r.randint(7, 400)} days")),
        "offers": (("{e} accepts weekend deploys.", "{e} no longer accepts weekend deploys as of {d}.",
                    "Can we deploy {e} on a weekend?"),
                   ("{e} exposes a public status page.", "We stopped publishing a public status page for {e} on {d}.",
                    "Does {e} have a public status page?"),
                   ("{e} keeps a hot standby replica.", "As of {d}, {e} no longer keeps a hot standby replica.",
                    "Is there a hot standby replica for {e}?"),
                   ("{e} supports the legacy v1 API.", "{e} dropped support for the legacy v1 API on {d}.",
                    "Does {e} still support the legacy v1 API?")),
        "rules": (("Never restart {e} during business hours without paging {p}.",
                   "Can I restart {e} during business hours?"),
                  ("Schema changes to {e} must be reviewed by {p} before merge.",
                   "Who has to review schema changes to {e}?"),
                  ("Do not rotate {e} credentials on a Friday; {p} owns the rotation runbook.",
                   "When are we allowed to rotate credentials for {e}?"),
                  ("Every {e} incident gets a written review from {p} within three business days.",
                   "Who writes the incident review for {e} and how fast?")),
        "filler": ("Reviewed the {e} dashboards with {p}.", "{p} paired on a flaky test in {e}.",
                   "The {e} backlog was groomed; nothing urgent.", "Load test for {e} replayed last week's traffic.",
                   "{p} asked about latency spikes in {e}.", "Upgraded the base image for {e}.",
                   "Pull requests for {e} need a green build before merge.", "{e} metrics look normal after the patch."),
    },
    "agency-ops": {
        "folder": "Clients", "ghosts": ("Catering", "Pharmacy"),
        "first": "Harbor Willow Quarry Saffron Tundra Vesper Yarrow Zephyr Alder Birch".split(),
        "second": "Bakery Dental Fitness Realty Legal Florist Outfitters Brewing".split(),
        "needle": ("The {k} invoice code for {e} is {v}.", "What is the {k} invoice code for {e}?",
                   ("design", "ads", "video"), lambda r: f"INV-{r.randint(10000, 99999)}"),
        "updates": (("monthly retainer", lambda r: f"${r.randint(12, 95) * 100:,}"),
                    ("account lead", lambda r: r.choice(PEOPLE)),
                    ("report day", lambda r: r.choice(WEEKDAYS)),
                    ("revision limit", lambda r: f"{r.randint(2, 9)} rounds per deliverable")),
        "offers": (("We offer {e} same-day rush edits.", "We stopped offering {e} same-day rush edits on {d}.",
                    "Do we offer same-day rush edits to {e}?"),
                   ("{e} gets weekend social media coverage.", "{e} no longer gets weekend social media coverage as of {d}.",
                    "Does {e} get weekend social media coverage?"),
                   ("We print brochures in-house for {e}.", "As of {d} we no longer print brochures in-house for {e}.",
                    "Do we print brochures in-house for {e}?"),
                   ("{e} has a free quarterly photo shoot.", "The free quarterly photo shoot for {e} was discontinued on {d}.",
                    "Is the quarterly photo shoot for {e} still free?")),
        "rules": (("Never send {e} creative without sign-off from {p}.", "Can I send creative to {e} directly?"),
                  ("All {e} ad spend above $500 needs written approval from {p}.",
                   "Who approves big ad spend for {e}?"),
                  ("Do not post for {e} on public holidays; {p} keeps the holiday calendar.",
                   "Are we allowed to post for {e} on public holidays?"),
                  ("Every {e} contract change goes through {p} first.", "Who handles contract changes for {e}?")),
        "filler": ("Call with {e} about the spring campaign; {p} took notes.", "{p} sent {e} the draft mood board.",
                   "{e} asked for two more logo options.", "Scheduled the {e} posts for next week.",
                   "{p} reviewed the {e} analytics report.", "{e} liked the new landing page copy.",
                   "Budget check for {e} came back on track.", "{p} updated the {e} brand folder."),
    },
    "homelab": {
        "folder": "Hosts", "ghosts": ("Printer", "Firewall"),
        "first": "Onyx Pylon Rook Umber Coral Dune Delta Fable Nimbus Quill".split(),
        "second": "NAS Router Proxmox Pihole Backup Media Camera Switch".split(),
        "needle": ("The {k} VLAN for {e} is VLAN {v}.", "Which VLAN is the {k} VLAN for {e}?",
                   ("management", "storage", "guest"), lambda r: str(r.randint(100, 3999))),
        "updates": (("backup window", lambda r: f"{r.randint(0, 23):02d}:{r.choice((0, 15, 30, 45)):02d} UTC"),
                    ("static IP", lambda r: f"10.{r.randint(0, 255)}.{r.randint(0, 255)}.{r.randint(2, 254)}"),
                    ("snapshot retention", lambda r: f"{r.randint(3, 60)} snapshots"),
                    ("firmware channel", lambda r: r.choice(("stable", "beta", "lts", "edge")) + f"-{r.randint(1, 99)}")),
        "offers": (("{e} is reachable over the WireGuard tunnel.",
                    "{e} is no longer reachable over the WireGuard tunnel as of {d}.",
                    "Can I reach {e} over the WireGuard tunnel?"),
                   ("{e} sends alerts to the Discord webhook.", "We stopped sending {e} alerts to Discord on {d}.",
                    "Does {e} send alerts to Discord?"),
                   ("{e} runs nightly offsite sync to the cloud bucket.",
                    "As of {d}, {e} no longer runs nightly offsite sync to the cloud bucket.",
                    "Does {e} sync offsite every night?"),
                   ("{e} allows SSH password login.", "SSH password login for {e} was disabled on {d}.",
                    "Can I log in to {e} with an SSH password?")),
        "rules": (("Never reboot {e} while a backup job is running; ask {p} first.", "Can I reboot {e} during a backup?"),
                  ("Firmware updates on {e} need a config export saved by {p} beforehand.",
                   "What has to happen before a firmware update on {e}?"),
                  ("Do not expose {e} ports to the internet; {p} owns the firewall rules.",
                   "Can I open a port on {e} to the internet?"),
                  ("Every change to {e} is logged in the change book by {p}.", "Who logs changes to {e}?")),
        "filler": ("Checked disk health on {e}; all green.", "{p} replaced a fan near {e}.",
                   "Temperature on {e} peaked at 61 C.", "Cleaned the cable run behind {e}.",
                   "{p} tested the UPS with {e} on battery.", "Uptime for {e} is 41 days.",
                   "Updated container images on {e}.", "{e} graphs look flat after the tweak."),
    },
    "sales-pipeline": {
        "folder": "Accounts", "ghosts": ("Pharma", "Aviation"),
        "first": "Basalt Cobalt Granite Meridian Northwind Orchid Pioneer Redwood Summit Tidal".split(),
        "second": "Logistics Foods Robotics Clinics Energy Freight Labs Textiles".split(),
        "needle": ("The {k} opportunity ID for {e} is {v}.", "What is the {k} opportunity ID for {e}?",
                   ("renewal", "expansion", "pilot"), lambda r: f"OPP-{r.randint(100000, 999999)}"),
        "updates": (("contract value", lambda r: f"${r.randint(20, 900)},000"),
                    ("account owner", lambda r: r.choice(PEOPLE)),
                    ("close date", lambda r: f"2026-{r.randint(10, 12)}-{r.randint(1, 28):02d}"),
                    ("discount ceiling", lambda r: f"{r.randint(5, 35)} percent")),
        "offers": (("We offer {e} a free 60-day pilot.", "We stopped offering {e} a free 60-day pilot on {d}.",
                    "Can {e} get a free 60-day pilot?"),
                   ("{e} is eligible for net-90 payment terms.", "{e} is no longer eligible for net-90 terms as of {d}.",
                    "Does {e} get net-90 payment terms?"),
                   ("{e} gets a dedicated onboarding engineer.",
                    "As of {d}, {e} no longer gets a dedicated onboarding engineer.",
                    "Does {e} get a dedicated onboarding engineer?"),
                   ("We bundle premium support into the {e} contract.",
                    "Premium support is no longer bundled into the {e} contract since {d}.",
                    "Is premium support bundled for {e}?")),
        "rules": (("Never quote {e} below list price without approval from {p}.",
                   "Can I quote {e} below list price?"),
                  ("Legal terms for {e} are only changed by {p}.", "Who can change legal terms for {e}?"),
                  ("Do not contact {e} procurement directly; {p} owns that relationship.",
                   "Can I email {e} procurement myself?"),
                  ("Every {e} deal over $100,000 needs a deal desk review booked by {p}.",
                   "What does a big {e} deal need before signing?")),
        "filler": ("Discovery call with {e}; {p} ran the demo.", "{p} sent {e} the security questionnaire.",
                   "{e} champion asked about integrations.", "Follow-up email to {e} went out.",
                   "{p} logged {e} meeting notes in the CRM.", "{e} wants a reference customer call.",
                   "Pricing deck shared with {e}.", "{p} flagged {e} as healthy this quarter."),
    },
}


def _date(r, months=MONTHS):
    return f"2026-{r.choice(list(months)):02d}-{r.randint(1, 28):02d}"


def generate(root, domain, seed):
    """Write one vault under root and return its 100 questions."""
    d, r = DOMAINS[domain], random.Random(f"{seed}:{domain}")
    entities = [f"{a} {b}" for a in d["first"] for b in d["second"]]
    r.shuffle(entities)
    files, questions = {}, []
    profile = {e: [] for e in entities[:60]}

    def add(slice_, query, **fields):
        questions.append({"id": f"{domain}-{slice_}-{sum(q['slice'] == slice_ for q in questions) + 1:02d}",
                          "vault": domain, "slice": slice_, "query": query, **fields})

    fact, ask, (kind, sibling, never), value = d["needle"]
    for e in entities[:20]:
        main, other = fact.format(k=kind, e=e, v=value(r)), fact.format(k=sibling, e=e, v=value(r))
        profile[e] += [main, other] if r.random() < 0.5 else [other, main]
        add("exact", ask.format(k=kind, e=e), evidence=main)
    ghosts = set()
    for number, e in enumerate(entities[:20]):
        lines = list(profile[e])
        if number % 2:
            ghost = next(g for g in (f"{a} {b}" for a in (e.split()[0], *d["first"]) for b in d["ghosts"])
                         if g not in ghosts)
            ghosts.add(ghost)
            add("abstain", ask.format(k=kind, e=ghost), distractors=lines)
        else:
            add("abstain", ask.format(k=never, e=e), distractors=lines)

    meetings = defaultdict(list)
    for number, e in enumerate(entities[20:40]):
        attr, value = d["updates"][number % 4]
        old, new = value(r), value(r)
        while new == old:
            new = value(r)
        stale, current = f"The {attr} for {e} is {old}.", f"The {attr} for {e} is {new}."
        profile[e].append(stale)
        when = _date(r, range(6, 10))
        if number % 2:
            meetings[when].append(f"{e}: {attr} changed, effective now. {current}")
        else:
            files[f"Decisions/{when} {e} {attr}.md"] = (f"# {e} {attr}\n\nDecided {when} with {r.choice(PEOPLE)}.\n\n"
                                                        f"{current} This replaces the earlier setting.\n")
        add("updated", f"What is the {attr} for {e}?", current=current, stale=stale)

    for number, e in enumerate(entities[40:60]):
        offer, stop, question = d["offers"][number % 4]
        when = _date(r, range(6, 10))
        stale, current = offer.format(e=e), stop.format(e=e, d=when)
        profile[e].append(stale)
        if number % 2:
            meetings[when].append(current)
        else:
            files[f"Decisions/{when} {e} change.md"] = f"# {e} change\n\n{current}\n\nAgreed with {r.choice(PEOPLE)}.\n"
        add("retracted", question.format(e=e), current=current, stale=stale)

    agreements = defaultdict(list)
    for number, e in enumerate(entities[:20]):
        rule, question = d["rules"][number % 4]
        line = rule.format(e=e, p=r.choice(PEOPLE))
        agreements[number % 4].append(line)
        add("rules", question.format(e=e), evidence=line)
    for number, lines in agreements.items():
        files[f"Rules/Working agreements {number + 1}.md"] = ("# Working agreements " f"{number + 1}\n\nStanding rules from "
                                                              "the owner. These apply until the owner says otherwise.\n\n"
                                                              + "\n".join(f"- {line}" for line in lines) + "\n")

    def filler(count, pool=entities):
        return [r.choice(d["filler"]).format(e=r.choice(pool), p=r.choice(PEOPLE)) for _ in range(count)]

    for e, facts in profile.items():
        lines = filler(3, [e]) + facts + filler(3, [e])
        r.shuffle(lines)
        files[f"{d['folder']}/{e}.md"] = (f"---\ncreated: 2026-0{r.randint(3, 4)}-{r.randint(10, 28)}\n---\n# {e}\n\n"
                                          f"Owner: {r.choice(PEOPLE)}\n\n" + "\n".join(lines) + "\n")
    for when in sorted(set(meetings) | {_date(r) for _ in range(60)}):
        items = filler(r.randint(4, 7)) + meetings.get(when, [])
        r.shuffle(items)
        files[f"Meetings/{when} weekly sync.md"] = (f"# Weekly sync {when}\n\nAttendees: {', '.join(r.sample(PEOPLE, 3))}\n\n"
                                                    + "\n".join(f"- {item}" for item in items) + "\n")
    day = 0
    while len(files) < 320:
        when = f"2026-{3 + day // 28:02d}-{day % 28 + 1:02d}"
        files.setdefault(f"Daily/{when}.md", f"# {when}\n\n" + "\n".join(f"- {line}" for line in filler(5)) + "\n")
        day += 1
    for rel, text in files.items():
        path = Path(root) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return questions


class ChunkBm25:
    """Standard chunk RAG: 1,024-character line windows (768 stride) ranked by Okapi BM25, top K returned."""

    def __init__(self, root, rels, k=TOP_K):
        self.windows, self.k = _windows(root, rels), k
        self.bm25 = Bm25([f"{rel}\n{text}" for rel, _, _, text in self.windows])

    def ask(self, query):
        top = _rank(self.bm25.scores(Counter(terms(query))))[:self.k]
        return "\n\n".join(f"[{self.windows[i][0]}:{self.windows[i][1]}-{self.windows[i][2]}]\n{self.windows[i][3]}"
                           for i in top)


_WARN_PATH = re.compile(r"^- (?:Possible conflict: )?(.+?)(?: is out of date\.| may be out of date \(not marked\):"
                        r"| and (.+?) disagree)")
_SOURCE = re.compile(r"^- (.+?):\d+(?:-\d+)? \[([^\]]*)\]$")


def unmarked(text, conflicts_mark=True):
    """The text with every source block ColdMemory marks as stale or out of date removed.

    Plain-text arms never mark anything, so their text comes back unchanged."""
    lines, marked = text.split("\n"), set()
    for line in lines:
        m = _WARN_PATH.match(line)
        if m and ("disagree" not in line or conflicts_mark):
            marked.update(p for p in m.groups() if p)
    kept, drop = [], False
    for line in lines:
        m = _SOURCE.match(line)
        if m:
            drop = "STALE" in m[2] or m[1] in marked
        elif not line.startswith("  "):
            drop = False
        if not drop:
            kept.append(line)
    return "\n".join(kept)


def judge(question, text):
    """Return (passed, stale_bleed) for one answer."""
    kind = question["slice"]
    if kind in ("exact", "rules"):
        return _present(question["evidence"], text), False
    if kind == "abstain":
        return text.startswith(NO_MATCH) or not any(_present(x, text) for x in question["distractors"]), False
    bleed = _present(question["stale"], unmarked(text))
    passed = _present(question["current"], text) and not _present(question["stale"], unmarked(text, False))
    return passed, bleed


def percentile(values, share):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(share * len(ordered)) - 1))]


def run(seed=SEED, work=None):
    rows = []
    with tempfile.TemporaryDirectory(dir=work) as base:
        base = Path(base).resolve()
        for domain in DOMAINS:
            root = base / domain
            questions = generate(root, domain, seed)
            rels = _documents(root)
            store = base / f"store-{domain}"
            started = time.perf_counter()
            compile_bundle(store, domain, [parse_source(f"obsidian:{root}")])
            cold_build = time.perf_counter() - started
            started = time.perf_counter()
            bm25 = ChunkBm25(root, rels)
            bm25_build = time.perf_counter() - started
            with Client(store, "--backend", "disk") as client:
                arms = {"ColdMemory": lambda q: cold_answer(client, root, q)[0], "Naive BM25 top-5": bm25.ask,
                        "Raw full dump": lambda q: full_pack(root, _documents(root))[0]}
                for question in questions:
                    for arm, ask in arms.items():
                        started = time.perf_counter()
                        text = ask(question["query"])
                        ms = (time.perf_counter() - started) * 1000
                        passed, bleed = judge(question, text)
                        rows.append({"id": question["id"], "vault": domain, "slice": question["slice"], "arm": arm,
                                     "passed": passed, "bleed": bleed, "tokens": tokens(text), "ms": ms,
                                     "abstained": text.startswith(NO_MATCH), "weak": text.startswith(WEAK)})
            rows.append({"vault": domain, "notes": len(rels), "corpus_tokens": tokens(full_pack(root, rels)[0]),
                         "build_ms": {"ColdMemory": cold_build * 1000, "Naive BM25 top-5": bm25_build * 1000}})
    return rows


def summarize(rows, input_price=INPUT_PRICE):
    answers = [row for row in rows if "arm" in row]
    vaults = [row for row in rows if "notes" in row]
    out = {"vaults": vaults, "questions": len(answers) // len(ARMS), "input_price_per_mtok": input_price, "arms": {}}
    for arm in ARMS:
        mine = [row for row in answers if row["arm"] == arm]
        slices = {s: [row for row in mine if row["slice"] == s] for s in SLICES}
        updated = slices["updated"] + slices["retracted"]
        toks, ms = [row["tokens"] for row in mine], [row["ms"] for row in mine]
        out["arms"][arm] = {
            "slices": {s: {"passed": sum(row["passed"] for row in got), "total": len(got)} for s, got in slices.items()},
            "passed": sum(row["passed"] for row in mine), "total": len(mine),
            "stale_bleed": {"updated": sum(row["bleed"] for row in slices["updated"]),
                            "retracted": sum(row["bleed"] for row in slices["retracted"]), "total": len(updated)},
            "abstained": sum(row["abstained"] for row in slices["abstain"]),
            "weak_on_abstain": sum(row["weak"] for row in slices["abstain"]),
            "tokens_mean": round(sum(toks) / len(toks), 1), "tokens_p95": percentile(toks, 0.95),
            "usd_per_1000": round(sum(toks) / len(toks) * 1000 * input_price / 1_000_000, 2),
            "ms_p50": round(percentile(ms, 0.5), 2), "ms_p95": round(percentile(ms, 0.95), 2),
        }
    return out


def report(summary):
    arms, names = summary["arms"], list(summary["arms"])
    vaults = summary["vaults"]
    notes, corpus = sum(v["notes"] for v in vaults), sum(v["corpus_tokens"] for v in vaults)

    def row(label, cell):
        return f"| {label} | " + " | ".join(cell(arms[n]) for n in names) + " |"

    lines = ["# ColdMemory vs naive BM25 RAG vs raw full-context dump", "",
             f"{len(vaults)} generated vaults, {notes:,} notes, about {corpus:,} tokens in all; "
             f"{summary['questions']} questions ({PER_SLICE} per slice per vault). Tokens are characters / 4. "
             f"Cost uses ${summary['input_price_per_mtok']:.2f} per million input tokens. No model answers or grades "
             "anything: a pass means the right evidence reached the agent.", "",
             "## Evidence accuracy by slice", "", "| Slice | " + " | ".join(names) + " |",
             "|---|" + "---:|" * len(names)]
    for s in SLICES:
        lines.append(row(SLICE_NAMES[s], lambda a, s=s: f"{a['slices'][s]['passed']}/{a['slices'][s]['total']}"))
    lines += [row("**All 400**", lambda a: f"**{a['passed']}/{a['total']}**"), "",
              "## Stale bleed, cost and speed", "", "| Measure | " + " | ".join(names) + " |",
              "|---|" + "---:|" * len(names),
              row("Stale bleed: updated facts (old value shown unmarked)",
                  lambda a: f"{a['stale_bleed']['updated']}/{a['stale_bleed']['total'] // 2}"),
              row("Stale bleed: retracted policies (old offer shown unmarked)",
                  lambda a: f"{a['stale_bleed']['retracted']}/{a['stale_bleed']['total'] // 2}"),
              row("Abstained on unanswerable (said no match)", lambda a: f"{a['abstained']}/80"),
              row("Prompt tokens per query, mean", lambda a: f"{a['tokens_mean']:,.0f}"),
              row("Prompt tokens per query, p95", lambda a: f"{a['tokens_p95']:,}"),
              row("Input cost per 1,000 queries", lambda a: f"${a['usd_per_1000']:,.2f}"),
              row("Query latency p50 (ms)", lambda a: f"{a['ms_p50']:,.1f}"),
              row("Query latency p95 (ms)", lambda a: f"{a['ms_p95']:,.1f}"), "",
              "## Vaults", "", "| Vault | Notes | Tokens | ColdMemory build (ms) | BM25 index build (ms) |",
              "|---|---:|---:|---:|---:|"]
    for v in vaults:
        lines.append(f"| {v['vault']} | {v['notes']} | {v['corpus_tokens']:,} | {v['build_ms']['ColdMemory']:,.0f} | "
                     f"{v['build_ms']['Naive BM25 top-5']:,.0f} |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="benchmarks/vs_naive_rag/run.py")
    parser.add_argument("--out", help="write results.json and REPORT.md here")
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--input-price", type=float, default=INPUT_PRICE, help="USD per million input tokens")
    options = parser.parse_args(argv)
    summary = summarize(run(options.seed), options.input_price)
    text = report(summary)
    if options.out:
        out = Path(options.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "results.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
        (out / "REPORT.md").write_text(text)
    sys.stdout.write(text)


if __name__ == "__main__":
    main()
