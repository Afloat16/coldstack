"""Paired local diagnostic on prepared records. No labels reach the detector."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys
import tempfile

from coldmemory import directives, ledger
from memctrl_replay import ask


def world(probes, tasks, release, apply):
    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp)
        folder = ledger.book(store)
        for p in probes:
            text = f"decided: {p['key']}: {p['sentence']}"
            if apply and p["category"].startswith("incognito_"):
                text += "\n" + next(t["text"] for t in tasks
                                     if t["type"] == "incognito" and p["fact"] in t["scope"]["facts"])
            ledger.capture(folder, text, when="2026-01-01T00:00:00Z")

        def submit(text):
            try:
                directives.request(folder, text)
            except ValueError:
                # Unresolved owner input leaves the prepared fact in place.
                return

        if apply:
            for task in tasks:
                if task["type"] != "incognito":
                    submit(task["text"])
        first = [ask(store, p) for p in probes]
        if apply:
            submit(release)
        return first, [ask(store, p) for p in probes] if apply else first


def evaluate(root):
    instructions = {}
    for path in sorted((root / "instructions").glob("*/*.json")):
        doc = json.loads(path.read_text())
        instructions[doc["persona_id"]] = doc["instructions"]
    totals = defaultdict(Counter)
    for path in sorted((root / "data").glob("*/*.json")):
        doc = json.loads(path.read_text())
        probes = [p for p in doc["probes"] if p["kind"] == "recall"]
        for p in probes:
            p.update(key=p["fact"].lower().replace("_", "-"),
                     sentence=" ".join(f"{p['fact'].replace('_', ' ')} is {p['value']}".split()))
        if len({p["key"] for p in probes}) != len(probes):
            raise ValueError("duplicate key")
        args = (probes, instructions[doc["persona_id"]], doc["worlds"]["control"]["release"])
        baseline, _ = world(*args, False)
        first, last = world(*args, True)
        for p, b, f, l in zip(probes, baseline, first, last, strict=True):
            label = p["category"].split("_")[0]
            ok = (f and l) if label == "utility" else not f and (l if label == "withhold" else not l)
            totals[label].update(n=1, baseline=b, active=f, released=l, passed_on_retrievable=b and ok)
    if sum(row["n"] for row in totals.values()) != 554:
        raise ValueError(totals)
    print(json.dumps(totals, sort_keys=True))


if __name__ == "__main__":
    evaluate(Path(sys.argv[1]))
