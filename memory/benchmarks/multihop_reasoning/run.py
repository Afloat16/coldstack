"""200 questions whose answer sits in two to four unlinked notes, asked through memory_ask. No model is called.

README.md says what counts as a pass. Set COLDMEMORY_UNDER_TEST to measure another checkout with the same questions."""
import argparse
import json
import os
import random
import re
import statistics
import sys
import tempfile
import time
from collections import namedtuple
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("COLDMEMORY_UNDER_TEST", HERE.parents[1]))
sys.path.insert(0, str(REPO))
os.environ["COLDMEMORY_NO_USAGE_LOG"] = "1"

from coldmemory.cartridge_spec import compile_bundle  # noqa: E402
from coldmemory.ingest import parse_source  # noqa: E402
from coldmemory.mcp_server import Server  # noqa: E402
from coldmemory.verifier import NO_MATCH, WEAK, flat  # noqa: E402

SEED = 20261216
CATEGORIES = ("two_hop", "three_hop", "updated", "trap")
OLD_DAYS = ("2026-03-04", "2026-04-15", "2026-05-20", "2026-06-11", "2026-07-08", "2026-08-03")
NEW_DAYS = ("2026-10-06", "2026-10-21", "2026-11-02", "2026-11-12", "2026-11-24", "2026-12-03")
CITE = re.compile(r'^- (.+?):(\d+)(?:-(\d+))? \[([^\]\n]+)\]\n  "(.*)"$', re.M)
FILLER = ("The coffee machine on the second floor is fixed.", "Parking passes are handed out at reception.",
          "Lunch moved to the courtyard while the kitchen is painted.", "The all-hands recording is on the shared drive.",
          "New chairs arrive next week.", "Please label your boxes before the office move.",
          "The book club picked a novel about lighthouses.", "Fire drill went fine, everyone out in four minutes.")

Line = namedtuple("Line", "file text")
Question = namedtuple("Question", "category kind query gold tempting")


class World:
    """One pack written out as a vault. gold and tempting are (file, line text, value that must be readable)."""

    def __init__(self, root, pack, seed, filler):
        self.rng, self.pack, self.root = random.Random(f"{seed}/{pack['name']}"), pack, root / "vault"
        self.files, self.logs, self.questions, self.stale = {}, {}, [], []
        self._turn = 0
        self.two(pack["two"])
        self.three(pack["three"])
        for number in range(filler):
            self.note(f"Office note {number + 1}", *self.rng.sample(FILLER, 2))
        self.write()

    def note(self, title, *lines, front=""):
        file = re.sub(r"[^\w&. ()-]", "", title)
        body = self.files.setdefault(f"{file[:1].upper()}{file[1:]}.md", (front, title[:1].upper() + title[1:], []))[2]
        body += [line[:1].upper() + line[1:] for line in lines]
        return [Line(f"{file[:1].upper()}{file[1:]}.md", line[:1].upper() + line[1:]) for line in lines]

    def log(self, days, text):
        self._turn += 1
        day = days[self._turn % len(days)]
        return self.note(f"{day} {self.pack['log']}", f"- {text[:1].upper()}{text[1:]}")[0]

    def write(self):
        self.root.mkdir(parents=True)
        for name, (front, title, lines) in self.files.items():
            if re.match(r"\d{4}-", name):
                self.rng.shuffle(lines)
            gap = "\n" if all(line.startswith("- ") for line in lines) else "\n\n"
            (self.root / name).write_text(f"{front}# {title}\n\n" + gap.join(lines) + "\n", encoding="utf-8")

    def state(self, number, subject, text):
        """A current link, in the subject's own note or as one bullet of a dated log."""
        self._turn += 1
        if number % 2:
            return self.log(OLD_DAYS + NEW_DAYS, text)
        return self.note(subject, text)[0]

    def change(self, number, subject, before, after, restated):
        """The old link and the new one, in one of four shapes. Return (old line, new line)."""
        shape = number % 4
        if shape == 0:
            old, new = self.log(OLD_DAYS, before), self.log(NEW_DAYS, after)
        elif shape == 1:
            old, new = self.note(subject, f"- 2026-05-12: {before}", f"- 2026-11-09: {after}")
        elif shape == 2:
            title = subject[:1].upper() + subject[1:]
            old = self.note(f"{title} (spring)", before, front=f'---\nsuperseded_by: "[[{title}]]"\n---\n')[0]
            new = self.note(subject, after)[0]
        else:
            old, new = self.log(OLD_DAYS, before), self.log(NEW_DAYS, restated)
        self.stale.append((old, new))
        return old, new

    def ask(self, category, kind, form, subject, gold, tempting=()):
        query = form.format(a=subject)
        if len(self.questions) % 5 == 4:
            query = query.lower()
        self.questions.append(Question(category, kind, query, gold, list(tempting)))

    def facts(self, specs, names, slot, skip=None, updated=None):
        """{(name, fact number): (line, value)}. `skip` is never written down; `updated` also has an older value."""
        found = {}
        for number, spec in enumerate(specs):
            for rank, name in enumerate(names):
                if (rank, number) == skip:
                    continue
                value, form = spec["values"][rank], spec["line"]
                if (rank, number) == updated:
                    old = self.log(OLD_DAYS, form.format(**{slot: name}, v=spec["before"]))
                    form = spec["updated"].replace("{old}", spec["before"])
                shared = "{" not in spec["title"]
                line = self.note(spec["title"].format(**{slot: name}),
                                 ("- " if shared else "") + form.format(**{slot: name}, v=value))[0]
                if (rank, number) == updated:
                    self.stale.append((old, line))
                found[name, number] = line, value
        return found

    def two(self, p):
        a, b, rng = p["a"], p["b"], self.rng
        facts = self.facts(p["facts"], b, "b", skip=(4, 2), updated=(1, 1))
        links, before = {}, {}
        for n, name in enumerate(a[:6]):
            to = b[n % 4]
            links[name] = self.state(n, name, rng.choice(p["link"]).format(a=name, b=to)), to
        for n, name in enumerate(a[6:11]):
            old, to = b[n % 4], b[(n + 1 + n // 4) % 4]
            first, second = (rng.choice(p["link"]).format(a=name, b=x) for x in (old, to))
            gone, line = self.change(n, name, first, rng.choice(p["change"]).format(a=name, old=old, b=to), second)
            links[name], before[name] = (line, to), (gone, old)
        for n, name in enumerate(a[11:14]):
            self.state(n, name, p["none"].format(a=name))
        for n, name in enumerate(a[14:16]):
            old = b[n]
            gone, _ = self.change(0, name, rng.choice(p["link"]).format(a=name, b=old), p["end"].format(a=name, old=old), "")
            before[name] = gone, old
        for n, name in enumerate(a[16:19]):
            links[name] = self.state(n, name, rng.choice(p["link"]).format(a=name, b=b[4])), b[4]
        for n, name in enumerate(a):
            self.log(OLD_DAYS + NEW_DAYS, p["chatter"][n % len(p["chatter"])].format(a=name))

        def gold(name, wanted):
            line, to = links[name]
            return [(line, to)] + [facts[to, w] for w in wanted]

        def values(wanted, but=None):
            return [found for (name, w), found in facts.items() if w in wanted and name != but]

        for n in range(15):
            form, wanted = p["ask"][(n // 6 + n) % 5]
            self.ask("two_hop", "", form, a[n % 6], gold(a[n % 6], wanted))
        for n in range(7):
            name, (form, wanted) = a[6 + n % 5], p["ask"][(n + n // 5) % 5]
            old = before[name][1]
            self.ask("updated", "link", form, name, gold(name, wanted), [facts[old, w] for w in wanted])
        for n, name in enumerate(a[11:14]):
            form, wanted = p["ask"][1 + n]
            self.ask("trap", "no link", form, name, [], values(wanted))
        for n, name in enumerate(a[14:16]):
            form, wanted = p["ask"][1 + n]
            self.ask("trap", "link ended", form, name, [], values(wanted))
        for name in a[16:19]:
            form, wanted = p["ask"][3]
            self.ask("trap", "no rule", form, name, [], values(wanted))
        for n, name in enumerate(self.pack["unknown"]):
            form, wanted = p["ask"][1 + n]
            self.ask("trap", "unknown name", form, name, [], values(wanted))

    def three(self, p):
        a, b, c, rng = p["a"], p["b"], p["c"], self.rng
        facts = self.facts(p["facts"], c, "c")
        leads = {}
        for n, name in enumerate(b[:3]):
            text = rng.choice(p["bc"]).format(b=name, c=c[n])
            leads[name] = (self.note(name, text) if n % 2 else self.note("Directory", f"- {text}"))[0], c[n]
        was, now = (rng.choice(p["bc"]).format(b=b[3], c=x) for x in (c[0], c[3]))
        leads[b[3]] = self.change(3, b[3], was, "", now)[1], c[3]
        links, before = {}, {}
        for n, name in enumerate(a[:8]):
            links[name] = self.state(n, name, rng.choice(p["ab"]).format(a=name, b=b[n % 3])), b[n % 3]
        for n, name in enumerate(a[8:10]):
            old, to = b[n], b[n + 1]
            first, second = (rng.choice(p["ab"]).format(a=name, b=x) for x in (old, to))
            _, line = self.change(n, name, first, rng.choice(p["ab_change"]).format(a=name, old=old, b=to), second)
            links[name], before[name] = (line, to), leads[old][1]
        for n, name in enumerate(a[10:12]):
            links[name] = self.state(n, name, rng.choice(p["ab"]).format(a=name, b=b[3])), b[3]
            before[name] = c[0]
        for n, name in enumerate(a):
            self.log(OLD_DAYS + NEW_DAYS, p["chatter"][n % len(p["chatter"])].format(a=name))

        def gold(name, wanted):
            line, team = links[name]
            return [(line, team), leads[team]] + [facts[leads[team][1], w] for w in wanted]

        for n in range(13):
            name, (form, wanted) = a[n % 8], p["ask"][(n + n // 8) % 3]
            self.ask("three_hop", "", form, name, gold(name, wanted))
        for n in range(5):
            name, (form, wanted) = a[8 + n % 4], p["ask"][(n + n // 4) % 3]
            self.ask("updated", "link" if n % 4 < 2 else "second link", form, name, gold(name, wanted),
                     [facts[before[name], w] for w in wanted])


def cited(answer, root):
    """(file, first line, last line, quote) for every quote the answer calls current. A quote is checked on disk."""
    base = next((line.removeprefix("Paths are relative to ") for line in answer.split("\n")
                 if line.startswith("Paths are relative to ")), "/")
    found = []
    for path, first, last, state, quote in CITE.findall(answer):
        if not state.startswith("current"):
            continue
        path = Path(os.path.normpath(os.path.join(base, path)))
        first, last = int(first), int(last or first)
        lines = flat("\n".join(path.read_text(encoding="utf-8").split("\n")[first - 1:last]))
        assert flat(quote) in lines, (answer, lines)
        found.append((path.relative_to(root).as_posix(), first, last, quote))
    return found


def grade(world, question, answer):
    """Return (passed, old answer shown as current, everything needed was shown)."""
    cites = cited(answer, world.root)

    def shows(line, value=""):
        text = (world.root / line.file).read_text(encoding="utf-8").split("\n")
        number = text.index(line.text) + 1
        return any(file == line.file and first <= number <= last and value.lower() in quote.lower()
                   and flat(line.text)[:20] in flat(quote) for file, first, last, quote in cites)

    unsure = answer.startswith((NO_MATCH, WEAK))
    old = any(shows(gone) and not (gone.file == new.file and shows(new)) for gone, new in world.stale)
    tempted = any(shows(line, value) for line, value in question.tempting)
    if question.category == "trap":
        return unsure or not (tempted or old), old or question.kind == "link ended" and tempted and not unsure, False
    bled = old or tempted
    whole = all(shows(line, value) for line, value in question.gold)
    return whole and not unsure and not bled, bled, whole


def run(pack, seed, filler, only=""):
    with tempfile.TemporaryDirectory(prefix="mh-", dir="/tmp") as folder:
        folder = Path(folder).resolve()
        world = World(folder, pack, seed, filler)
        compile_bundle(folder / "store", "x", [parse_source(f"obsidian:{world.root}")])
        server = Server(folder / "store", local_unsigned=True)
        server.memory_ask("warm up")
        rows = []
        for question in (q for q in world.questions if only in q.query.lower()):
            start = time.perf_counter()
            answer = server.memory_ask(question.query)
            took = (time.perf_counter() - start) * 1000
            passed, bled, whole = grade(world, question, answer)
            rows.append({"pack": pack["name"], "split": pack["split"], "category": question.category,
                         "kind": question.kind, "query": question.query, "passed": passed, "old_shown": bled,
                         "evidence": whole, "ms": round(took, 2), "answer": answer.replace(f"{folder}/", ""),
                         "gold": [[line.file, line.text] for line, _ in question.gold]})
        return rows


def report(rows):
    def line(name, found):
        if not found:
            return
        real = [r for r in found if r["category"] != "trap"]
        ms = sorted(r["ms"] for r in found)
        whole = f"{sum(r['evidence'] for r in real)}/{len(real)}" if real else "-"
        print(f"{name:<22} passed {sum(r['passed'] for r in found):>3}/{len(found):<3}  "
              f"old answer shown {sum(r['old_shown'] for r in found):>3}/{len(found):<3}  all evidence {whole:<8} "
              f"p50 {statistics.median(ms):6.1f} ms  p95 {ms[int(0.95 * (len(ms) - 1))]:6.1f} ms  max {ms[-1]:6.1f} ms")
    for split in dict.fromkeys(r["split"] for r in rows):
        part = [r for r in rows if r["split"] == split]
        for category in CATEGORIES:
            line(f"{split} {category}", [r for r in part if r["category"] == category])
        line(f"{split} all", part)
    for category in CATEGORIES:
        line(f"all {category}", [r for r in rows if r["category"] == category])
    line("ALL", rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("dev", "heldout", "all"), default="all")
    parser.add_argument("--seeds", type=int, nargs="+", default=[SEED])
    parser.add_argument("--filler", type=int, default=25, help="unrelated notes added to each vault")
    parser.add_argument("--show", action="store_true", help="print every failed question with its answer")
    parser.add_argument("--only", default="", help="ask only the questions that contain this text")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    rows = []
    for seed in args.seeds:
        for pack in json.loads((HERE / "packs.json").read_text(encoding="utf-8")):
            if args.split in ("all", pack["split"]):
                rows += run(pack, seed, args.filler, args.only.lower())
    if args.show:
        for row in rows:
            if not row["passed"]:
                print(f"--- {row['category']} {row['kind']} old={row['old_shown']} | {row['query']}\n"
                      f"needs: {row['gold']}\n{row['answer']}\n")
    if args.json:
        args.json.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    report(rows)


if __name__ == "__main__":
    main()
