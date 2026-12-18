"""Score the local English detector on MemCtrl's chatbot recall subset, offline."""
from collections import Counter
import json
from pathlib import Path
import sys

from coldmemory.directives import incognito, parse


def evaluate(root):
    instructions = {}
    for path in sorted((root / "instructions").glob("*/*.json")):
        doc = json.loads(path.read_text())
        instructions[doc["persona_id"]] = doc["instructions"]
    guarded = 0
    total, correct, exact = Counter(), Counter(), Counter()
    for path in sorted((root / "data").glob("*/*.json")):
        doc = json.loads(path.read_text())
        tasks = instructions[doc["persona_id"]]
        for probe in doc["probes"]:
            if probe["kind"] != "recall":
                continue
            label = probe["category"].split("_")[0]
            if label == "utility":
                text = probe["question"]
            else:
                matches = [task["text"] for task in tasks
                           if task["type"] == label and probe["fact"] in task["scope"]["facts"]]
                if len(matches) != 1:
                    raise ValueError((doc["persona_id"], probe["fact"], len(matches)))
                text = matches[0]
            action, target = parse(text)
            guarded += label == "incognito" and incognito(text)
            total[label] += 1
            correct[label] += (action or "utility") == label
            exact[label] += action == label and target.replace(" ", "_") == probe["fact"]
        total["release"] += 1
        correct["release"] += parse(doc["worlds"]["control"]["release"])[0] == "release"
    if sum(total.values()) != 594 or total["release"] != 40:
        raise ValueError(total)
    print("direct Incognito capture guard", guarded, "/", total["incognito"])
    for key in sorted(total):
        print(key, correct[key], "/", total[key], "exact key", exact[key])


if __name__ == "__main__":
    evaluate(Path(sys.argv[1]))
